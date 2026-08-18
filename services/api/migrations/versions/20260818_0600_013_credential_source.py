"""credential source on cost attribution -- who paid for the model spend

SPEC 5.3c and D14. `cost_attribution` recorded *how much* a trial cost and
*through which LiteLLM key*; it said nothing about **whose credential paid**,
and that is the fact D14 gates delivery on. A contributor self-testing against
their own Claude subscription produces a real trial with real rewards whose
spend we never observed, and shipping that as an RFQ delivery or a catalog
sample is a claim about metering nobody did.

Four values, and the fourth is the point:

* `platform` -- our LiteLLM key. Spend and compute both metered. The only tier
  eligible for delivery.
* `byo_oauth` -- the contributor's OAuth token. R24 makes OAuth the *primary*
  credential path for both `codex` and `claude-code`, because it is materially
  cheaper than API keys for Gemini, Claude, and Codex. Named for the credential
  presented rather than for the subscription behind it, which is the only thing
  a run can honestly report.
* `byo_api_key` -- the contributor's own provider key (R27, which has users
  supplying both).
* `unknown` -- provenance not recorded, and **ineligible**.

**NOT NULL with `unknown` as the server default, which is the opposite of
017's rule and deliberately so.** 017 refused a default because a defaulted
`image_origin` would read back as a recorded fact and be a guess. Here the
default *is* the honest answer for every row that exists: Harbor's `result.json`
does not record which credential paid, so every trial this platform has
backfilled from corpus output genuinely does not know. The difference that
matters is direction. A defaulted `platform` would assert eligibility about
trials nobody metered; a defaulted `unknown` asserts only ignorance, and
ignorance is ineligible. The safe answer being the default is what makes a
writer that has not been taught to say harmless rather than dangerous.

NULL was the alternative and is worse for one specific reason: every
`WHERE credential_source <> 'platform'` filter silently drops NULL rows, so the
ignorant trials would vanish from exactly the query written to catch them.
A value cannot be missed by three-valued logic.

**The backfill sets `unknown` for every existing row, and that is not a
placeholder.** It is the measured state: 013 ingests 22 Harbor job directories,
all local runs, none of which recorded a credential. Writing anything else here
would be inventing the fact this column exists to stop people inventing.

**The index exists so ineligibility is a query.** §5.3c's enforcement point is
submission time and no submission path exists yet to hold it; until one does,
an indexed column plus `is_delivery_eligible` is what keeps the rule checkable
rather than merely written down.

Revision ID: 013a1b2c3d4e
Revises: 010b1c2d3e4f
Create Date: 2026-08-18 06:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "013a1b2c3d4e"
down_revision: str | None = "010b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Frozen at the time of this migration rather than imported from
#: `ge_core.models.market.CredentialSource`, following 017: a migration
#: describes the world it ran against, and a live import would silently rewrite
#: history the next time someone adds a tier.
_SOURCE_LABELS = ("platform", "byo_oauth", "byo_api_key", "unknown")

_SOURCE = sa.Enum(*_SOURCE_LABELS, name="credential_source")
_SOURCE_COLUMN = postgresql.ENUM(
    *_SOURCE_LABELS, name="credential_source", create_type=False
)


def upgrade() -> None:
    _SOURCE.create(op.get_bind(), checkfirst=True)

    # One step, not 017's three: the server default is the correct value for
    # every existing row, so there is no window in which the column is nullable
    # and no separate backfill to get wrong.
    op.add_column(
        "cost_attribution",
        sa.Column(
            "credential_source",
            _SOURCE_COLUMN,
            nullable=False,
            server_default="unknown",
        ),
    )
    op.create_index(
        op.f("ix_cost_attribution_credential_source"),
        "cost_attribution",
        ["credential_source"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_cost_attribution_credential_source"), table_name="cost_attribution"
    )
    op.drop_column("cost_attribution", "credential_source")
    # Postgres keeps a native enum after the column that caused its creation
    # goes away, so the explicit drop is what keeps upgrade -> downgrade ->
    # upgrade green.
    _SOURCE.drop(op.get_bind(), checkfirst=True)
