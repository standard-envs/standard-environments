"""The schema can ship while the previous API still owns reviewer settings."""

import runpy
from io import StringIO
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations

_REVISION = (
    Path(__file__).resolve().parents[1] / "migrations/versions/20261214_proxy_routes.py"
)


def test_expand_only_adds_optional_proxy_capabilities() -> None:
    """Check the full upgrade SQL for defaults, constraints and data writes."""
    sql = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql}
    )
    with Operations.context(context):
        runpy.run_path(str(_REVISION))["upgrade"]()
    assert sql.getvalue().strip() == (
        "ALTER TABLE user_credentials ADD COLUMN proxy_capabilities JSONB;"
    )
