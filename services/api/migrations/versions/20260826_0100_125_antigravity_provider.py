"""125: persist Antigravity as a distinct credential provider.

Harbor's `antigravity-cli` agent and rewardkit's `agy` judge are driven by an
Antigravity CLI OAuth token -- minted by a browser sign-in against an
Antigravity subscription, consumed through `AGY_*` variables, and carrying no
API-key path at all. None of that is a Google API credential, and the pair
`google`/`oauth_subscription` is deliberately unmaterialisable because Gemini's
subscription terms are unresearched. Reusing it would make credentials already
in the vault runnable under a meaning nobody registered them under, so the
label is new rather than borrowed.

Revision ID: 125a1b2c3d4e
Revises: 116b1c2d3e4f
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "125a1b2c3d4e"
down_revision: str | None = "116b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A newly added PostgreSQL enum value cannot be used until the transaction
    # adding it commits. Registration may begin immediately after this revision,
    # so make that commit boundary explicit rather than migration-runner-specific.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE credential_provider ADD VALUE IF NOT EXISTS 'antigravity'"
        )


def downgrade() -> None:
    # PostgreSQL has no safe DROP VALUE. Never rewrite credential rows or rebuild
    # their enum implicitly: live Antigravity provenance makes this downgrade
    # lossy, while an unused additive label is harmless at the parent revision.
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM user_credentials WHERE provider::text = 'antigravity'
          ) THEN
            RAISE EXCEPTION 'cannot downgrade: Antigravity credentials exist';
          END IF;
        END $$
        """
    )
