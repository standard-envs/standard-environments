"""Category B -- users, identities, contributors (SPEC 7.1).

Real columns, real foreign keys, real enums. No jsonb anywhere in this half of
the schema: these are records we write, constrain, and join on, so none of
category A's reasoning applies. `world_settings` -- rl-studio's jsonb
god-object of ~40 booleans plus a dozen embedded config systems -- is the exact
failure mode this rule exists to prevent, and it came from applying jsonb where
plain columns belonged.

Three tables rather than one, for one reason each.

`users` holds what we own: an opaque id, a role, capability flags. `identities`
holds what a provider owns: `(provider, subject)`. Splitting them is the entire
lesson of SPEC 1.3 -- rl-studio stored Clerk's subject *as* the user id, which
put a vendor's ID format into a CHECK constraint and 17 foreign keys and made
the provider unremovable. Here `user_id` is an opaque string that nothing may
parse, and a provider swap inserts rows into `identities` and touches nothing
else.

`contributors` is separate because contributor standing is earned, not declared.
A lab never has one; folding those columns into `users` would make them nullable
for most rows and would tempt reputation logic into the identity path.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, pg_enum
from ge_core.models.user import (
    Capability,
    ContributorStatus,
    OrganizationKind,
    OrganizationRole,
    Role,
)
from ge_core.ports.identity import BillingPlan


class User(Base):
    """An account.

    Role is a single column and capabilities are flags (SPEC 6.2): no role
    tables, no scopes, no subroles, nothing to join through to answer "can they
    do this?".
    """

    __tablename__ = "users"
    __table_args__ = (
        sa.CheckConstraint(
            "follow_origin IS NULL OR follow_origin IN ('manual', 'auto')",
            name="follow_origin_closed",
        ),
    )

    #: Opaque and provider-independent. There is deliberately no format check
    #: here -- a CHECK constraint on the shape of this string is precisely the
    #: mistake SPEC 1.3 documents.
    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    role: Mapped[Role] = mapped_column(
        pg_enum(Role, "role"), nullable=False, index=True
    )
    #: The one displayed name: the profile save writes it as first and last name;
    #: fixture and import accounts carry a label here instead.
    display_name: Mapped[str | None] = mapped_column(sa.Text)
    #: The verified `email` from the signed token or WorkOS profile, never typed
    #: and never a key: two accounts may share one.
    email: Mapped[str | None] = mapped_column(sa.Text)
    first_name: Mapped[str | None] = mapped_column(sa.Text)
    last_name: Mapped[str | None] = mapped_column(sa.Text)
    github_username: Mapped[str | None] = mapped_column(sa.Text)
    linkedin_url: Mapped[str | None] = mapped_column(sa.Text)
    website_url: Mapped[str | None] = mapped_column(sa.Text)
    is_active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    #: Settings' "Keep a record of my gateway calls"; a change asks the worker to write
    #: the switch LiteLLM's record callback reads on each call.
    record_gateway_calls: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    #: Account-wide fork update setting (`manual` or `auto`); null resolves to `manual`.
    follow_origin: Mapped[str | None] = mapped_column(sa.Text)
    display_scrub_generation: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0"
    )
    #: Every key this account reads with, rewritten by the database when a grant, owner,
    #: role or account status changes (`services/user_permissions.py`); never set here.
    permissions: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    #: Raised by one each time `permissions` changes.
    # Review (#2983, unused counter) invalid: STA-71 publishes this counter to Zero,
    # whose viewer query mints the browser a fresh token when it moves.
    permissions_generation: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default="0"
    )
    created_at: Mapped[datetime] = created_at()


class AccountProfileRow(Base):
    """One account's owner-only row for the replica; `write_account_profile` writes it.

    It copies `users` fields, none of them secret."""

    __tablename__ = "account_profile_rows"

    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    first_name: Mapped[str | None] = mapped_column(sa.Text)
    last_name: Mapped[str | None] = mapped_column(sa.Text)
    github_username: Mapped[str | None] = mapped_column(sa.Text)
    linkedin_url: Mapped[str | None] = mapped_column(sa.Text)
    website_url: Mapped[str | None] = mapped_column(sa.Text)
    profile_complete: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    record_gateway_calls: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )


class PeopleDirectoryRow(Base):
    """One account as the owner reads it. Email stays off the published `users` row."""

    __tablename__ = "people_directory_rows"

    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    display_name: Mapped[str | None] = mapped_column(sa.Text)
    email: Mapped[str | None] = mapped_column(sa.Text)
    github_username: Mapped[str | None] = mapped_column(sa.Text)
    linkedin_url: Mapped[str | None] = mapped_column(sa.Text)
    website_url: Mapped[str | None] = mapped_column(sa.Text)
    role: Mapped[str] = mapped_column(sa.Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    has_identity: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    owner_key: Mapped[str] = mapped_column(sa.Text, nullable=False)


class PeopleInvitation(Base):
    """A pending WorkOS invitation stored for the owner's replica read."""

    __tablename__ = "people_invitations"

    invitation_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    email: Mapped[str] = mapped_column(sa.Text, nullable=False)
    state: Mapped[str] = mapped_column(sa.Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    owner_key: Mapped[str] = mapped_column(sa.Text, nullable=False)


class PeopleDirectoryState(Base):
    """The owner's deletion-sync facts and when the pending list was last stored."""

    __tablename__ = "people_directory_state"

    state_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    checked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    interval_seconds: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    configured: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    invitations_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    invitation_epoch: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    snapshot_issued: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    snapshot_stored: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    owner_key: Mapped[str] = mapped_column(sa.Text, nullable=False)


class UserCapability(Base):
    """One capability grant.

    A child table rather than an array column because a capability is a *grant*
    -- something that gets awarded, audited, and revoked, and that queries
    filter on ("every reviewer"). Arrays are for ordered scalars nobody joins
    against; this is neither.
    """

    __tablename__ = "user_capabilities"

    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    capability: Mapped[Capability] = mapped_column(
        pg_enum(Capability, "capability"), primary_key=True
    )
    granted_at: Mapped[datetime] = created_at()


class Identity(Base):
    """A provider's claim on a user.

    `(provider, subject)` is the primary key because that pair is what an
    incoming token resolves, and it must resolve to exactly one person.
    Multiple rows per user is the point: a contributor who signs in with GitHub
    today and SSO after an acquisition keeps the same `user_id`, and every
    foreign key in the system keeps pointing at the right person.
    """

    __tablename__ = "identities"

    #: "dev", "github", "oidc:<issuer>" -- opaque to us by design.
    provider: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    subject: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: Last attempted recovery, including empty or failed responses.
    profile_lookup_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    created_at: Mapped[datetime] = created_at()


class Contributor(Base):
    """Earned standing for a user who builds tasks.

    Reputation is stored as its *inputs*, never as a score. A single opaque
    number cannot be appealed, cannot be explained to the contributor whose
    payout it affects, and cannot be recomputed when the weighting changes --
    and the weighting will change.
    """

    __tablename__ = "contributors"
    __table_args__ = (
        sa.CheckConstraint(
            "calibration_score IS NULL "
            "OR (calibration_score >= 0.0 AND calibration_score <= 1.0)",
            name="calibration_score_range",
        ),
        sa.CheckConstraint(
            "accepted_task_count >= 0 AND rejected_task_count >= 0 "
            "AND benchmark_inclusion_count >= 0",
            name="counts_non_negative",
        ),
    )

    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    handle: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    status: Mapped[ContributorStatus] = mapped_column(
        pg_enum(ContributorStatus, "contributor_status"),
        nullable=False,
        default=ContributorStatus.QUALIFYING,
        index=True,
    )
    accepted_task_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    rejected_task_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    benchmark_inclusion_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    #: Mean judge-vs-GT agreement across this contributor's accepted tasks.
    #: NULL until they have graded trials to measure -- zero would read as
    #: "measured, and terrible".
    calibration_score: Mapped[float | None] = mapped_column(sa.Float)
    bio: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()


class ContributorDomain(Base):
    """A domain a contributor works in.

    Its own table because RFQ matching queries it from the other direction
    ("who can build finance tasks"), which an array on `contributors` answers
    only with a scan.
    """

    __tablename__ = "contributor_domains"

    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("contributors.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    domain: Mapped[str] = mapped_column(sa.Text, primary_key=True, index=True)


class IdentityDeletion(Base):
    """Durable provider tombstones, including subjects that have never signed in."""

    __tablename__ = "identity_deletions"
    provider: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    subject: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    deleted_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    recorded_at: Mapped[datetime] = created_at()


class IdentityEventCursor(Base):
    """The last committed deletion event for one configured provider environment."""

    __tablename__ = "identity_event_cursors"
    provider: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    event_id: Mapped[str | None] = mapped_column(sa.Text)
    checked_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )


class SessionRevocation(Base):
    """Durable revocation of one WorkOS session in a configured provider."""

    __tablename__ = "session_revocations"
    provider: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    session_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    created_at: Mapped[datetime] = created_at()


class SessionRevocationCursor(Base):
    """The last committed session revocation event for a provider environment."""

    __tablename__ = "session_revocation_cursors"
    provider: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    event_id: Mapped[str] = mapped_column(sa.Text, nullable=False)


class ApiKey(Base):
    """A durable API key (SPEC 402): `prefix` is the only clear part stored;
    `key_hash` is sha256(salt + secret) and the secret never reaches this table."""

    __tablename__ = "api_keys"
    __table_args__ = (
        sa.Index(
            "ix_api_keys_workflow_id",
            "workflow_id",
            postgresql_where=sa.text("workflow_id IS NOT NULL"),
        ),
    )

    prefix: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    workflow_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="SET NULL"),
        nullable=True,
    )
    salt: Mapped[str] = mapped_column(sa.Text, nullable=False)
    key_hash: Mapped[str] = mapped_column(sa.Text, nullable=False)
    label: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class ApiKeyEvent(Base):
    """One create or revoke of an API key, by its owner (Settings) or an operator (CLI).

    Kept when the key row goes; `prefix` is the key's public half, never its secret."""

    __tablename__ = "api_key_events"
    __table_args__ = (
        sa.CheckConstraint("action IN ('created', 'revoked')", name="action"),
        sa.CheckConstraint("actor IN ('owner', 'operator')", name="actor"),
    )

    event_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(), primary_key=True
    )
    prefix: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    action: Mapped[str] = mapped_column(sa.Text, nullable=False)
    actor: Mapped[str] = mapped_column(sa.Text, nullable=False)
    at: Mapped[datetime] = created_at()


class Organization(Base):
    """Billing unit (`personal`, `shared`, or `internal`); separate from task `orgs`."""

    __tablename__ = "organizations"
    __table_args__ = (
        sa.CheckConstraint("char_length(btrim(name)) > 0", name="name_present"),
        sa.CheckConstraint(
            "kind <> 'personal' OR created_by IS NOT NULL",
            name="personal_has_creator",
        ),
        sa.CheckConstraint(
            "stripe_customer_id IS NULL OR kind <> 'internal'",
            name="stripe_customer_billable",
        ),
        sa.CheckConstraint(
            "stripe_usage_from IS NULL OR kind <> 'internal'",
            name="stripe_usage_billable",
        ),
        sa.Index(
            "uq_organizations_stripe_customer_id",
            "stripe_customer_id",
            unique=True,
            postgresql_where=sa.text("stripe_customer_id IS NOT NULL"),
        ),
        sa.Index(
            "uq_organizations_personal_owner",
            "created_by",
            unique=True,
            postgresql_where=sa.text("kind = 'personal'"),
        ),
        sa.Index(
            "uq_organizations_internal_singleton",
            "kind",
            unique=True,
            postgresql_where=sa.text("kind = 'internal'"),
        ),
    )

    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        default=uuid4,
        server_default=sa.text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    kind: Mapped[OrganizationKind] = mapped_column(
        pg_enum(OrganizationKind, "organization_kind"), nullable=False
    )
    #: Creator of a personal/shared org; NULL for the seeded singleton internal org.
    created_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = created_at()
    #: Attempts launched from here on post ledger charges; NULL is not enrolled, and a
    #: trigger refuses a time already past (ADR-0039).
    charges_from: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    stripe_customer_id: Mapped[str | None] = mapped_column(sa.Text)
    stripe_usage_from: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )


class OrganizationBilling(Base):
    """An organization's plan and balance; a trigger adds the row with the organization,
    and only `ledger_entries` moves the balance (ADR-0043)."""

    __tablename__ = "organization_billing"

    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="CASCADE"),
        primary_key=True,
    )
    plan: Mapped[BillingPlan] = mapped_column(
        pg_enum(BillingPlan, "organization_billing_plan"),
        nullable=False,
        server_default=BillingPlan.PREPAID.value,
    )
    #: Credits less debits on `organization:<id>`; accepted work can take it below zero,
    #: and the launch gate starts no new work there (ADR-0046).
    balance_cents: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default="0"
    )


class StarterGrant(Base):
    """The one stored starter amount a personal organization gets at enrollment;
    no row, no grant (ADR-0043)."""

    __tablename__ = "starter_grant"
    __table_args__ = (
        sa.CheckConstraint("singleton", name="one_row"),
        sa.CheckConstraint("amount_cents > 0", name="amount_positive"),
    )

    singleton: Mapped[bool] = mapped_column(
        sa.Boolean, primary_key=True, server_default=sa.true()
    )
    amount_cents: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)


class OrganizationMember(Base):
    """One user's membership and flat role (`owner` or `member`) in an organization."""

    __tablename__ = "organization_members"
    __table_args__ = (sa.Index("ix_organization_members_user", "user_id"),)

    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[OrganizationRole] = mapped_column(
        pg_enum(OrganizationRole, "organization_role"),
        nullable=False,
        server_default=OrganizationRole.MEMBER.value,
    )
    created_at: Mapped[datetime] = created_at()


class OrganizationInvitation(Base):
    """One organization invitation, kept until joined, declined, revoked or replaced.

    `people_invitations` cannot hold it: its sync deletes accepted rows."""

    __tablename__ = "organization_invitations"
    __table_args__ = (
        sa.CheckConstraint(
            "email = lower(btrim(email)) AND email <> ''", name="email_normalized"
        ),
        #: Email first, because an account's received list looks them up by email alone.
        sa.Index(
            "uq_organization_invitations_email",
            "email",
            "organization_id",
            unique=True,
        ),
    )

    invitation_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        default=uuid4,
        server_default=sa.text("gen_random_uuid()"),
    )
    organization_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("organizations.organization_id", ondelete="CASCADE"),
        nullable=False,
    )
    email: Mapped[str] = mapped_column(sa.Text, nullable=False)
    role: Mapped[OrganizationRole] = mapped_column(
        pg_enum(OrganizationRole, "organization_role"), nullable=False
    )
    invited_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()
