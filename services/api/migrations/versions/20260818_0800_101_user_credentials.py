"""the credential vault -- per-user OAuth tokens and provider keys

SPEC 5.3c, 8.4j, R14/R24/R27. 013 added `credential_source` to
`cost_attribution` and every existing row backfilled to `unknown`, because
Harbor's `result.json` does not record which credential paid. This table is
what lets a run record something better than `unknown`: the platform now knows
whose credential it injected, because it is the thing that injected it.

**The column that is missing is the point.** `secret_ref` holds a reference
resolved through `ge_core.ports.secrets.SecretStore` -- `file:<32 hex>` locally,
a Secret Manager resource name in the cloud -- and there is no column here that
could hold a plaintext secret. A dump of this table is a list of opaque handles
plus metadata. That is a schema property rather than an application discipline,
which is why it is worth a migration note: application discipline is what fails
quietly.

**Two native enums rather than text.** `provider` and `kind` decide the billing
tier (`credential_source_for`) and the licensing posture (R24: an Anthropic
OAuth token may drive the `claude-code` harness and nothing else). 102 derives
an entire agent roster from these two values, so a free-text column here is a
wrong answer that looks like an answer -- and one that would let a typo present
as an unrunnable agent with no diagnosis.

Labels are frozen literals rather than imported from
`ge_core.models.credential`, following 013 and 017: a migration describes the
world it ran against, and a live import would silently rewrite history the next
time someone adds a provider.

**Revocation is a timestamp and there is no ON DELETE for it.** A `byo_oauth`
row in `cost_attribution` has to stay joinable to the credential that produced
it long after the token is dead, or "how was this delivered trajectory
produced?" stops being answerable. The material is destroyed on revocation by
the secret store; the row is not.

The unique index is partial on `revoked_at IS NULL`. A user registering the
same key twice while both are live is a mistake -- they cannot tell which of
two identical rows a run used -- but re-adding a key they deliberately revoked
is rotation, and a total unique index would refuse it.

Revision ID: 101a1b2c3d4e
Revises: 018a1b2c3d4e
Create Date: 2026-08-18 08:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "101a1b2c3d4e"
down_revision: str | None = "018a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Frozen at the time of this migration. See the module docstring.
_PROVIDER_LABELS = ("anthropic", "openai", "google")
_KIND_LABELS = ("oauth_subscription", "api_key")

_PROVIDER = sa.Enum(*_PROVIDER_LABELS, name="credential_provider")
_KIND = sa.Enum(*_KIND_LABELS, name="credential_kind")


def upgrade() -> None:
    _PROVIDER.create(op.get_bind(), checkfirst=True)
    _KIND.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "user_credentials",
        sa.Column("credential_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=False),
        sa.Column(
            "provider",
            postgresql.ENUM(*_PROVIDER_LABELS, name="credential_provider", create_type=False),
            nullable=False,
        ),
        sa.Column(
            "kind",
            postgresql.ENUM(*_KIND_LABELS, name="credential_kind", create_type=False),
            nullable=False,
        ),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("secret_ref", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("hint", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("length(label) > 0", name=op.f("ck_user_credentials_label_not_empty")),
        sa.CheckConstraint(
            "length(secret_ref) > 0",
            name=op.f("ck_user_credentials_secret_ref_not_empty"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.user_id"],
            name=op.f("fk_user_credentials_user_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("credential_id", name=op.f("pk_user_credentials")),
        sa.UniqueConstraint("secret_ref", name=op.f("uq_user_credentials_secret_ref")),
    )
    op.create_index(
        op.f("ix_user_credentials_user_id"), "user_credentials", ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_user_credentials_fingerprint"),
        "user_credentials",
        ["fingerprint"],
        unique=False,
    )
    op.create_index(
        "uq_user_credentials_live_fingerprint",
        "user_credentials",
        ["user_id", "provider", "fingerprint"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "ix_user_credentials_live",
        "user_credentials",
        ["user_id", "provider"],
        unique=False,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    # 013 recorded *which tier* paid. This records *which credential*, which is
    # what makes revocation-as-a-timestamp worth anything: the row survives
    # revocation precisely so a past trial can still be joined to it, and
    # without a column pointing at it the surviving row answers nothing.
    # Nullable because a platform-metered run has no user credential.
    op.add_column(
        "cost_attribution", sa.Column("credential_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_cost_attribution_credential_id"),
        "cost_attribution",
        "user_credentials",
        ["credential_id"],
        ["credential_id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_cost_attribution_credential_id"),
        "cost_attribution",
        ["credential_id"],
        unique=False,
    )

    # A queued job remembers *which* credential to use, not the credential.
    # Resolution happens one step before the subprocess launch, so the
    # plaintext's lifetime is a launch rather than however long the job waited
    # in the queue -- which is the difference between a token in `pg_dump` and
    # a token in a child process.
    op.add_column(
        "job_submissions", sa.Column("credential_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_job_submissions_credential_id"),
        "job_submissions",
        "user_credentials",
        ["credential_id"],
        ["credential_id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_job_submissions_credential_id"),
        "job_submissions",
        type_="foreignkey",
    )
    op.drop_column("job_submissions", "credential_id")
    op.drop_index(
        op.f("ix_cost_attribution_credential_id"), table_name="cost_attribution"
    )
    op.drop_constraint(
        op.f("fk_cost_attribution_credential_id"),
        "cost_attribution",
        type_="foreignkey",
    )
    op.drop_column("cost_attribution", "credential_id")
    op.drop_index("ix_user_credentials_live", table_name="user_credentials")
    op.drop_index("uq_user_credentials_live_fingerprint", table_name="user_credentials")
    op.drop_index(op.f("ix_user_credentials_fingerprint"), table_name="user_credentials")
    op.drop_index(op.f("ix_user_credentials_user_id"), table_name="user_credentials")
    op.drop_table("user_credentials")
    # Postgres keeps a native enum after the table that caused its creation
    # goes away, so the explicit drops are what keep upgrade -> downgrade ->
    # upgrade green (013's lesson).
    _KIND.drop(op.get_bind(), checkfirst=True)
    _PROVIDER.drop(op.get_bind(), checkfirst=True)
