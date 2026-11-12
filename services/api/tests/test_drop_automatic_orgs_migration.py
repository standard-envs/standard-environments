"""The one-time removal of orgs that publishing claimed for nobody's benefit."""

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "c4e8a2d6f1b3"
HEAD = "d3f7a1c9e5b2"


def _add_user(conn: sa.Connection, user_id: str, role: str) -> None:
    """One account row with *role*."""
    conn.execute(
        sa.text("INSERT INTO users (user_id, role) VALUES (:id, :role)"),
        {"id": user_id, "role": role},
    )


def _add_org(
    conn: sa.Connection,
    name: str,
    creator: str,
    *,
    display_name: str | None = None,
    installation: int | None = None,
    members: tuple[str, ...] = (),
) -> None:
    """An org owned by its creator, as `_claim` writes it, plus any further members."""
    conn.execute(
        sa.text(
            "INSERT INTO orgs (name, display_name, github_login, "
            "github_installation_id, created_by) VALUES (:name, :display, :login, "
            ":install, :creator)"
        ),
        {
            "name": name,
            "display": display_name,
            "login": None if installation is None else f"gh-{name}",
            "install": installation,
            "creator": creator,
        },
    )
    for user_id, role in ((creator, "owner"), *((m, "member") for m in members)):
        conn.execute(
            sa.text(
                "INSERT INTO org_members (org, user_id, role, added_by) "
                "VALUES (:org, :user, :role, :creator)"
            ),
            {"org": name, "user": user_id, "role": role, "creator": creator},
        )


def test_automatic_claims_go_and_hand_made_orgs_stay(database_url):
    """Bare admin and own-id claims go; a name, link, second member or a
    contributor's claim of a shared name keeps its org."""
    with temporary_migrated_database(database_url, purpose="automatic-orgs") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                for user_id, role in (
                    ("boss", "admin"),
                    ("pal", "dev"),
                    ("alice", "contributor"),
                    ("bob", "contributor"),
                ):
                    _add_user(conn, user_id, role)
                _add_org(conn, "bench", "boss")
                _add_org(conn, "palbench", "pal")
                _add_org(conn, "alice", "alice")
                _add_org(conn, "named", "boss", display_name="Named")
                _add_org(conn, "linked", "boss", installation=7)
                _add_org(conn, "shared", "boss", members=("bob",))
                _add_org(conn, "acme", "alice")

            command.upgrade(config, HEAD)

            with engine.connect() as conn:
                orgs = set(conn.scalars(sa.text("SELECT name FROM orgs")))
                members = set(conn.scalars(sa.text("SELECT org FROM org_members")))
        finally:
            engine.dispose()
    assert orgs == {"named", "linked", "shared", "acme"}
    assert members == orgs
