"""The group migration keys each stored CLI model list by credential kind, and its
downgrade puts each good list back under the sign-in that listed it."""

import importlib.util
import json
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

PATH = Path("services/api/migrations/versions/20261117_user_cli_model_groups.py")
#: The codex sign-ins of one user: two live subscriptions, a live API key, and a
#: subscription revoked after it listed.
LISTER = "51d63db1-0000-4000-8000-0000000000a1"
REFUSED = "51d63db1-0000-4000-8000-0000000000a2"
KEY = "51d63db1-0000-4000-8000-0000000000b1"
REVOKED = "51d63db1-0000-4000-8000-0000000000c1"


def _at(hour: int) -> str:
    """An ISO time on 2026-11-10, as `record_listing` stored `listed_at`."""
    return f"2026-11-10T{hour:02d}:00:00+00:00"


def _listed(version: str, hour: int, slugs: list[str], reason: str | None = None):
    """One sign-in's entry as the per-sign-in release's sweep stored it, before any
    entry carried a `cause`."""
    models = [
        {
            "id": slug,
            "harbor_model_name": f"openai/{slug}",
            "display_name": slug,
            "efforts": ["low", "high"],
            "default_effort": "low",
        }
        for slug in slugs
    ]
    return {
        "models": models,
        "listed_at": _at(hour),
        "reason": reason,
        "reported_version": None if reason else version,
    }


#: One codex row as the per-sign-in release left it: lists keyed by sign-in.
BEFORE: dict[str, Any] = {
    "0.157.1": {LISTER: _listed("0.157.1", 1, ["gpt-6.1-sol"])},
    "0.159.3": {
        # A failed relisting kept this list and stamped when it was tried.
        LISTER: {
            **_listed("0.159.3", 2, ["gpt-6.1-sol", "gpt-6-astra"]),
            "checked_at": _at(6),
        },
        REFUSED: _listed("0.159.3", 0, ["gpt-6.1-sol"]),
    },
    "0.161.0": {
        REFUSED: _listed("0.161.0", 3, [], "credential_unusable"),
        KEY: _listed("0.161.0", 4, [], "provider_unavailable"),
    },
    "0.163.0": {REVOKED: _listed("0.163.0", 5, ["gpt-6.2-nova"])},
}
#: Each group's newest good list per release, naming its lister and the refused
#: sign-in; a group with a good list keeps no failure, as the sweep records it, and
#: every entry gains the `cause` key a reader may index (review finding, 2026-11-17).
AFTER: dict[str, Any] = {
    "0.157.1": {
        "oauth_subscription": {
            **BEFORE["0.157.1"][LISTER],
            "cause": None,
            "listed_with": LISTER,
            "unusable": [REFUSED],
        }
    },
    "0.159.3": {
        "oauth_subscription": {
            **BEFORE["0.159.3"][LISTER],
            "cause": None,
            "listed_with": LISTER,
            "unusable": [REFUSED],
        }
    },
    "0.161.0": {
        "api_key": {
            **BEFORE["0.161.0"][KEY],
            "cause": None,
            "listed_with": None,
            "unusable": [],
        }
    },
}
#: The downgrade's row: each good list under its lister; failures go.
DOWNGRADED: dict[str, Any] = {
    "0.157.1": {LISTER: {**BEFORE["0.157.1"][LISTER], "cause": None}},
    "0.159.3": {LISTER: {**BEFORE["0.159.3"][LISTER], "cause": None}},
}


def _migration():
    """Load the group migration's module from its file."""
    spec = importlib.util.spec_from_file_location("user_cli_model_groups", PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed(connection: sa.Connection) -> None:
    """The user, its four codex sign-ins and its row in the per-sign-in shape."""
    connection.execute(
        sa.text("INSERT INTO users (user_id, role) VALUES ('grouped', 'contributor')")
    )
    for credential_id, kind, revoked in (
        (LISTER, "oauth_subscription", False),
        (REFUSED, "oauth_subscription", False),
        (KEY, "api_key", False),
        (REVOKED, "oauth_subscription", True),
    ):
        connection.execute(
            sa.text(
                "INSERT INTO user_credentials (credential_id, user_id, provider, kind,"
                " label, secret_ref, fingerprint, hint, revoked_at) VALUES"
                " (CAST(:id AS uuid), 'grouped', 'openai',"
                " CAST(:kind AS credential_kind), :label, :ref, :label, 'sk-…',"
                " CASE WHEN :revoked THEN now() END)"
            ),
            {
                "id": credential_id,
                "kind": kind,
                "label": credential_id,
                "ref": f"file:{credential_id}",
                "revoked": revoked,
            },
        )
    waiting = {
        "credential_id": LISTER,
        "version": "0.159.3",
        "requested_at": _at(7),
        "claimed_until": None,
        "attempts": 0,
    }
    connection.execute(
        sa.text(
            "INSERT INTO user_cli_models (user_id, harness, versions, requested)"
            " VALUES ('grouped', 'codex', CAST(:versions AS jsonb),"
            " CAST(:requested AS jsonb))"
        ),
        {"versions": json.dumps(BEFORE), "requested": json.dumps([waiting])},
    )


def test_the_group_migration_keys_lists_by_kind_and_back(database_url):
    """2026-11-17 (orchestrator ruling 5): one real-shaped row through the upgrade and
    the downgrade; requests of either shape are dropped both ways."""
    migration = _migration()
    with temporary_migrated_database(database_url, purpose="cli-groups") as url:
        config = _alembic_config(url)
        command.downgrade(config, migration.down_revision)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))

        def stored() -> tuple[Any, Any]:
            """The row's `versions` and `requested` as PostgreSQL holds them."""
            with engine.connect() as connection:
                return (
                    connection.execute(
                        sa.text(
                            "SELECT versions, requested FROM user_cli_models "
                            "WHERE user_id = 'grouped' AND harness = 'codex'"
                        )
                    )
                    .one()
                    ._tuple()
                )

        try:
            with engine.begin() as connection:
                _seed(connection)
            command.upgrade(config, migration.revision)
            upgraded = stored()
            command.downgrade(config, migration.down_revision)
            downgraded = stored()
        finally:
            engine.dispose()

    assert upgraded == (AFTER, [])
    assert downgraded == (DOWNGRADED, [])
