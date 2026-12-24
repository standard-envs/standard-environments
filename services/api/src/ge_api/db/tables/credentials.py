"""Category B -- the credential vault (SPEC 5.3c, 8.4j, R14/R24/R27).

One table, and the interesting thing about it is what it does **not** have: a
column that could hold a plaintext secret. `secret_ref` is a reference resolved
through `ge_core.ports.secrets.SecretStore`, so a `pg_dump` of this table
yields opaque handles rather than every contributor's OAuth token. That is the
single design decision this file exists to enforce, and `\\d user_credentials`
is how it is checked (ticket 101's acceptance).

Everything else follows from three rules.

**Revocation is a timestamp, never a delete.** `cost_attribution` records which
tier a past trial ran under, and answering "whose credential produced this
delivered trajectory?" a year later requires the row to still be there. A
DELETE would take the provenance with it and leave a `byo_oauth` cost row
pointing at nothing. The *material* is destroyed on revocation -- that is the
store's job -- and the metadata survives.

**`provider` and `kind` are native enums.** They decide the billing tier
(`credential_source_for`) and the licensing posture (R24: an Anthropic OAuth
token may drive `claude-code` and nothing else). A text column here is a wrong
answer that looks like an answer, and 102 derives a whole agent roster from
these two values.

**`fingerprint` is what makes a duplicate detectable without a read path.**
The API never returns a secret, so "have I already added this key?" cannot be
answered by comparing values -- it is answered by comparing salted digests,
which is also what lets the UI say `sk-ant-…4f2a` without holding anything
usable.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)


class UserTailnet(Base):
    """One owner's reusable Tailscale auth key, stored separately from proxy keys."""

    __tablename__ = "user_tailnets"
    __table_args__ = (sa.UniqueConstraint("user_id", "tailnet_id"),)
    tailnet_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    label: Mapped[str] = mapped_column(sa.Text)
    secret_ref: Mapped[str] = mapped_column(sa.Text, unique=True)
    #: When this key was saved; null for one saved before STA-1431 kept the date.
    saved_at: Mapped[datetime | None] = mapped_column(Timestamp)
    revoked_at: Mapped[datetime | None] = mapped_column(Timestamp)


class UserCredential(Base):
    """One provider credential belonging to one user, OpenRouter-style (R14)."""

    __tablename__ = "user_credentials"
    __table_args__ = (
        # A user registering the same key twice is a mistake, not an intent --
        # they end up unable to tell which of two identical rows a run used.
        # Partial on `revoked_at IS NULL` so re-adding a key you revoked
        # deliberately still works, which is the actual rotation story.
        sa.Index(
            "uq_user_credentials_live_fingerprint",
            "user_id",
            "provider",
            "fingerprint",
            unique=True,
            postgresql_where=sa.text("revoked_at IS NULL"),
        ),
        # The vault's hot query: "which live credentials does this user hold?",
        # asked by the settings page, by 102's roster resolver, and by every
        # run launch.
        sa.Index(
            "ix_user_credentials_live",
            "user_id",
            "provider",
            postgresql_where=sa.text("revoked_at IS NULL"),
        ),
        sa.Index(
            "uq_user_credentials_live_default_path",
            "user_id",
            "provider",
            "kind",
            unique=True,
            postgresql_where=sa.text("is_default IS TRUE AND revoked_at IS NULL"),
        ),
        # The name is the address an SE key picks a saved key by, so it is one
        # person's to use once at a time; two people can use the same name.
        sa.Index(
            "uq_user_credentials_live_label",
            "user_id",
            "label",
            unique=True,
            postgresql_where=sa.text("revoked_at IS NULL"),
        ),
        sa.Index(
            "ix_user_credentials_display_next_at",
            "display_next_at",
            "credential_id",
            postgresql_where=sa.text("display_next_at IS NOT NULL"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "tailnet_id"],
            ["user_tailnets.user_id", "user_tailnets.tailnet_id"],
        ),
        sa.CheckConstraint("length(label) > 0", name="label_not_empty"),
        sa.CheckConstraint("length(secret_ref) > 0", name="secret_ref_not_empty"),
    )

    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, default=uuid4
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[CredentialProvider] = mapped_column(
        pg_enum(CredentialProvider, "credential_provider"), nullable=False
    )
    kind: Mapped[CredentialKind] = mapped_column(
        pg_enum(CredentialKind, "credential_kind"), nullable=False
    )
    #: The user's own name for it ("work subscription", "personal key"). Their
    #: words, because the fingerprint hint alone does not distinguish two keys
    #: from the same provider in any way a human recognises.
    label: Mapped[str] = mapped_column(sa.Text, nullable=False)
    tailnet_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    proxy_url: Mapped[str | None] = mapped_column(sa.Text)
    proxy_models: Mapped[list[str] | None] = mapped_column(JSONB)
    proxy_capabilities: Mapped[dict[str, dict[str, object]] | None] = mapped_column(
        JSONB
    )
    proxy_listed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: **A reference, not a secret.** Resolved through `SecretStore`; the local
    #: adapter's form is `file:<32 hex>` and the cloud adapter's is a Secret
    #: Manager resource name. Nothing here is usable as a credential.
    secret_ref: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    #: Salted digest of the secret (`ge_cli_core.scrubber.fingerprint`). Duplicate
    #: detection and run provenance, without a read path.
    fingerprint: Mapped[str] = mapped_column(sa.Text, nullable=False, index=True)
    #: The few characters safe to show -- `sk-ant-…4f2a`, or `auth.json` for a
    #: blob with no meaningful prefix. Stored rather than derived because
    #: deriving it would require reading the secret to render a list.
    hint: Mapped[str] = mapped_column(sa.Text, nullable=False)
    is_default: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false(), default=False
    )
    created_at: Mapped[datetime] = created_at()
    #: Touched when a run resolves this credential. The read side of "is this
    #: still in use?", which is what makes revoking an old key safe to do.
    last_used_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When the provider says the token stops working. Subscription tokens
    #: expire; SPEC 5.3c never says whether we refresh, prompt, or fail, so
    #: this ticket stores the fact and fails the run by name. Refresh is
    #: unspecified and deliberately not built (ticket 101 spec gap 3).
    expires_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Set on revocation. The row survives; the material does not.
    revoked_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Stored display answer; NULL means the worker must repair an older write.
    display_health: Mapped[CredentialHealth | None] = mapped_column(
        pg_enum(CredentialHealth, "credential_display_health"),
    )
    #: STA-223 reads these fields for Vault. REST still evaluates current health.
    display_unusable_reason: Mapped[str | None] = mapped_column(sa.Text)
    #: The next display transition, or an immediate repair requested by the trigger.
    display_next_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Replaced on every synchronized write so the trigger recognizes new writers.
    display_generation: Mapped[UUID | None] = mapped_column(sa.Uuid)
    #: The owner's admin key this API key reads its spend through; null when none.
    admin_credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="SET NULL"),
        index=True,
    )
    #: A balance the owner copied from the provider, in USD; set with its read day.
    stated_balance: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    #: The day the owner read `stated_balance`; Check usage subtracts spend after it.
    stated_balance_on: Mapped[date | None] = mapped_column(sa.Date)

    #: Private input generation captured before a Check usage provider request.
    usage_version: Mapped[UUID] = mapped_column(
        sa.Uuid, nullable=False, server_default=sa.text("gen_random_uuid()")
    )
    #: After an input edit, only version-aware checks can save another answer.
    usage_inputs_edited: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    #: Safe replica answer, cleared by the same transaction that changes its inputs.
    vault_usage: Mapped[dict | None] = mapped_column(JSONB)
    #: Exact decimal and calendar date, preserved through JSON for the replica.
    vault_stated_balance: Mapped[dict[str, str] | None] = mapped_column(JSONB)

    @property
    def is_live(self) -> bool:
        return self.revoked_at is None


class CredentialRenewal(Base):
    """The claim on a sign-in's renewal while its provider answers and no connection is
    held; one that ran out was left by a process that died, and the next replaces it."""

    __tablename__ = "credential_renewals"

    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: Whose claim it is: only the request that made this id may save the answer.
    claim_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    #: By the database's clock.
    ends_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)


class StoredCredentialUsage(Base):
    """A credential's last Check usage answer, replaced by the next click."""

    __tablename__ = "credential_usage_reads"

    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The credential's fingerprint when read; a replaced secret hides the read.
    fingerprint: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Private version of the credential whose allowance this check measured.
    usage_version: Mapped[UUID | None] = mapped_column(sa.Uuid)
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    detail: Mapped[str] = mapped_column(sa.Text, nullable=False)
    windows: Mapped[list[dict[str, object]]] = mapped_column(
        JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
    )
    balance: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    spent: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    checked_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: The entered balance the estimate used; a changed balance hides the read.
    stated_balance: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    stated_balance_on: Mapped[date | None] = mapped_column(sa.Date)
