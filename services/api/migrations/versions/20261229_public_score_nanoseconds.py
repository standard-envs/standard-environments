"""Allow nanosecond source durations in public score snapshots."""

from alembic import op

revision = "f61bd84092f1"
down_revision = "881ae12f63b4"
branch_labels = None
depends_on = None

_ORIGINAL_UNITS = "'milliseconds', 'seconds', 'minutes', 'hours'"


def _replace_runtime_check(units: str) -> None:
    """Keep the measured seconds and source field checks on both snapshot tables."""
    condition = (
        "(typical_runtime_sec IS NULL AND runtime_field_name IS NULL "
        "AND runtime_unit IS NULL) OR "
        "(typical_runtime_sec IS NOT NULL AND typical_runtime_sec > 0 "
        "AND typical_runtime_sec < 'Infinity'::float8 "
        "AND runtime_field_name IS NOT NULL "
        "AND runtime_field_name ~ '[^[:space:]]' "
        "AND runtime_unit IS NOT NULL "
        f"AND runtime_unit IN ({units}))"
    )
    for table in ("task_public_score_snapshots", "benchmark_public_score_snapshots"):
        name = op.f(f"ck_{table}_runtime")
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, condition)


def upgrade() -> None:
    """Accept nanoseconds alongside the existing source units."""
    _replace_runtime_check(f"'nanoseconds', {_ORIGINAL_UNITS}")


def downgrade() -> None:
    """Restore the original checks, rolling back if nanosecond rows remain."""
    _replace_runtime_check(_ORIGINAL_UNITS)
