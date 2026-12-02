"""Statement shapes recorded for a slow request, never the SQL text."""

import sqlalchemy as sa

from ge_api.db.tables import User
from ge_api.performance import _project
from ge_core.ports.identity import Role


async def _ok(send) -> None:
    """Close a probe response."""
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def test_a_multi_row_insert_with_an_expression_is_unclassified() -> None:
    """A multi-row insert with a text, literal, or function value is unclassified.
    A typed multi-row insert of plain values keeps its table."""
    expressed = sa.insert(User).values(
        [
            {"user_id": "a", "display_name": sa.text("now()")},
            {"user_id": "b", "display_name": sa.literal_column("secret")},
            {"user_id": "c", "display_name": sa.func.now()},
        ]
    )
    assert _project(expressed) == "unclassified"
    plain = sa.insert(User).values(
        [
            {"user_id": "a", "role": Role.CONTRIBUTOR},
            {"user_id": "b", "role": Role.CONTRIBUTOR},
        ]
    )
    assert _project(plain) == f"insert {User.__table__.fullname}"
