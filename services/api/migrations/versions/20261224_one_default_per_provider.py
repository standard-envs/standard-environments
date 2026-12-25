"""Allow one default credential per owner and provider, whatever its kind."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c41d7e9a5b20"
down_revision: str | None = "05a8e3bce654"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "user_credentials"
_OLD_INDEX = "uq_user_credentials_live_default_path"
_INDEX = "uq_user_credentials_live_default"
_LIVE_DEFAULT = "is_default IS TRUE AND revoked_at IS NULL"

#: Nothing records which mark came last, so an owner's marks at one provider all go,
#: except the only one that can run: that one is picked today.
# Review (a NULL `display_health` may hide an expired key) does not hold: NULL counts as
# able to run on purpose, so both marks go and one press sets one again, where keeping
# the other could spend on a key nobody chose. Every write since #3200 stores the health
# in its own transaction, and the worker fills a NULL as soon as the trigger leaves one.
_SETTLE = f"""
WITH marked AS (
    SELECT credential_id, user_id, provider,
        coalesce(display_health NOT IN ('expired', 'unsupported'), true) AS runs
    FROM user_credentials
    WHERE {_LIVE_DEFAULT}
)
UPDATE user_credentials c SET is_default = false
FROM marked m
WHERE c.credential_id = m.credential_id
    AND EXISTS (
        SELECT 1 FROM marked o
        WHERE o.user_id = m.user_id AND o.provider = m.provider
            AND o.credential_id <> m.credential_id
            AND (o.runs OR NOT m.runs)
    )
"""


def upgrade() -> None:
    """Drop the old index first: that lock keeps new marks out until the commit."""
    op.drop_index(_OLD_INDEX, table_name=_TABLE)
    # bounded: one update of the marks of each owner and provider that has several.
    cleared = op.get_bind().exec_driver_sql(_SETTLE).rowcount
    # The update's deferred triggers must run before Postgres builds the index.
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
    op.create_index(
        _INDEX,
        _TABLE,
        ["user_id", "provider"],
        unique=True,
        postgresql_where=sa.text(_LIVE_DEFAULT),
    )
    print(f"default marks cleared={cleared}", flush=True)


def downgrade() -> None:
    """Allow one mark per kind again; the cleared marks stay cleared."""
    op.create_index(
        _OLD_INDEX,
        _TABLE,
        ["user_id", "provider", "kind"],
        unique=True,
        postgresql_where=sa.text(_LIVE_DEFAULT),
    )
    op.drop_index(_INDEX, table_name=_TABLE)
