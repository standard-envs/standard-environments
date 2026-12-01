"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import sqlalchemy as sa

BEFORE = "f4b8d2e6a371"
CONFIRMED = "e1b6d3a9c704"


def _store(engine: sa.engine.Engine, kinds: dict[str, str | None]) -> None:
    """Store one owner and a public endpoint per label holding that server kind."""
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO users (user_id, role, display_name) "
                "VALUES ('confirmed-owner', 'contributor', 'owner')"
            )
        )
        for label, kind in kinds.items():
            connection.execute(
                sa.text(
                    "INSERT INTO model_endpoints (endpoint_id, user_id, label, access, "
                    "public_url, status, server_kind) VALUES (gen_random_uuid(), "
                    "'confirmed-owner', :label, 'public_url', 'https://s.test', "
                    "'connected', CAST(:kind AS server_kind))"
                ),
                {"label": label, "kind": kind},
            )
