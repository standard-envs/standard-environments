"""Give operators the member key of their own shared organization."""

from collections.abc import Sequence
from pathlib import Path
from runpy import run_path
from textwrap import dedent, indent

from alembic import op

revision: str = "4b97ca2f68de"
down_revision: str | None = "5c0e7d29b1a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PREVIOUS = run_path(str(Path(__file__).with_name("20261208_member_access_keys.py")))
_OLD_KEYS: str = _PREVIOUS["ACCOUNT_KEYS"]
_MEMBERS: str = _PREVIOUS["ACCOUNT_MEMBERS"]
# Move the membership lookup past the CASE that skips benchmark keys for operators.
_END = "            END\n"
_NEW_KEYS = _OLD_KEYS.replace(
    _MEMBERS + _END, _END + indent(dedent(_MEMBERS), " " * 12)
)
_REFRESH = """SELECT refresh_user_permissions(ARRAY(
    SELECT u.user_id FROM users u
    WHERE u.role IN ('admin', 'dev') AND EXISTS (
        SELECT 1 FROM organization_members m
        JOIN organizations o ON o.organization_id = m.organization_id
        WHERE m.user_id = u.user_id AND o.kind = 'shared')))"""


def _install(function: str) -> None:
    """Replace the key function before refreshing existing shared operators."""
    # bounded: function definition only.
    op.execute(function)
    # bounded: one write per shared operator whose keys differ.
    # 1 row when measured on 2026-12-22.
    op.execute(_REFRESH)


def upgrade() -> None:
    """Include shared membership for operators."""
    _install(_NEW_KEYS)


def downgrade() -> None:
    """Restore the non-operator membership rule and remove the extra keys."""
    _install(_OLD_KEYS)
