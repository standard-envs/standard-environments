"""Fix Terminal Bench 4.1 upstream source URL and v1.2.0 payload title in place."""

from __future__ import annotations

from alembic import op

revision: str = "c4e8a1b7d209"
down_revision: str = "9a25b0eb8b98"
branch_labels = None
depends_on = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"
_DATASET_NAME = "terminal-bench-4/terminal-bench-4"
_HISTORICAL_VERSIONS = ("1.0.0", "1.0.1", "1.1.0", "1.1.1", "1.1.2", "1.2.0")
_V120_VERSION = "1.2.0"
_OLD_SOURCE_UPSTREAM = "https://huggingface.co/datasets/harbor-framework/terminal-bench"
_NEW_SOURCE_UPSTREAM = "https://github.com/harbor-framework/terminal-bench"
_NEW_TITLE = "Terminal Bench 4.1"


def upgrade() -> None:
    """Fix TB4 source_upstream URL and update v1.2.0 harbor_payload title."""
    # bounded: stop waiting if acquiring a table lock takes over 2 seconds.
    op.execute(_LOCK_TIMEOUT_SQL)
    versions_sql = ", ".join(f"'{version}'" for version in _HISTORICAL_VERSIONS)
    # bounded: fixes at most the 6 historical terminal-bench-4 rows holding the HF URL.
    op.execute(
        "UPDATE canonical_dataset_publications "
        f"SET source_upstream = '{_NEW_SOURCE_UPSTREAM}' "
        f"WHERE name = '{_DATASET_NAME}' "
        f"AND version IN ({versions_sql}) "
        f"AND source_upstream = '{_OLD_SOURCE_UPSTREAM}'"
    )
    # bounded: updates 1 named row (terminal-bench-4 v1.2.0) payload title in place.
    op.execute(
        "UPDATE datasets "
        "SET harbor_payload = jsonb_set("
        f"harbor_payload, '{{title}}', to_jsonb('{_NEW_TITLE}'::text), true) "
        f"WHERE name = '{_DATASET_NAME}' "
        f"AND version = '{_V120_VERSION}' "
        f"AND COALESCE(harbor_payload->>'title', '') <> '{_NEW_TITLE}'"
    )


def downgrade() -> None:
    """Keep the source URL and title: they are source facts, not schema state."""
