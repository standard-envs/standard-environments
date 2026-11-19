"""The group migration keys each stored CLI model list by credential kind, and its
downgrade puts each good list back under the sign-in that listed it."""

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

PATH = Path("services/api/migrations/versions/20261117_user_cli_model_groups.py")
#: The codex sign-ins of one user: two live subscriptions, three live API keys, and a
#: subscription revoked after it listed.
LISTER = "51d63db1-0000-4000-8000-0000000000a1"
REFUSED = "51d63db1-0000-4000-8000-0000000000a2"
KEY = "51d63db1-0000-4000-8000-0000000000b1"
REFUSED_KEY = "51d63db1-0000-4000-8000-0000000000b2"
LATE_REFUSED_KEY = "51d63db1-0000-4000-8000-0000000000b3"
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
        # KEY failed, then REFUSED_KEY was refused: as the sweep does, the group shows
        # the failure that is not a refusal (review, 2026-11-18).
        KEY: _listed("0.161.0", 4, [], "provider_unavailable"),
        REFUSED_KEY: _listed("0.161.0", 5, [], "credential_unusable"),
    },
    "0.163.0": {
        REVOKED: _listed("0.163.0", 5, ["gpt-6.2-nova"]),
        # Refused at a newer release than KEY's failure, which the group still shows,
        # so KEY never reads this refusal (review, 2026-11-18).
        LATE_REFUSED_KEY: _listed("0.163.0", 6, [], "credential_unusable"),
    },
}
#: Each group's newest good list per release with its lister, refused sign-in and a
#: `cause` key; a group with a good list keeps no failure, as the sweep records it.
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
            "unusable": [REFUSED_KEY, LATE_REFUSED_KEY],
        }
    },
}
#: The downgrade's row: each good list under its lister; failures go.
DOWNGRADED: dict[str, Any] = {
    "0.157.1": {LISTER: {**BEFORE["0.157.1"][LISTER], "cause": None}},
    "0.159.3": {LISTER: {**BEFORE["0.159.3"][LISTER], "cause": None}},
}
#: A listing the per-sign-in release queued through LISTER before the upgrade.
WAITING = {
    "credential_id": LISTER,
    "version": "0.159.3",
    "requested_at": _at(7),
    "claimed_until": None,
    "attempts": 0,
}


def _migration():
    """Load the group migration's module from its file."""
    spec = importlib.util.spec_from_file_location("user_cli_model_groups", PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed(connection: sa.Connection) -> None:
    """The user, its six codex sign-ins and its row in the per-sign-in shape."""
    connection.execute(
        sa.text("INSERT INTO users (user_id, role) VALUES ('grouped', 'contributor')")
    )
    for credential_id, kind, revoked in (
        (LISTER, "oauth_subscription", False),
        (REFUSED, "oauth_subscription", False),
        (KEY, "api_key", False),
        (REFUSED_KEY, "api_key", False),
        (LATE_REFUSED_KEY, "api_key", False),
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
    connection.execute(
        sa.text(
            "INSERT INTO user_cli_models (user_id, harness, versions, requested)"
            " VALUES ('grouped', 'codex', CAST(:versions AS jsonb),"
            " CAST(:requested AS jsonb))"
        ),
        {"versions": json.dumps(BEFORE), "requested": json.dumps([WAITING])},
    )


def _up_and_down(database_url, during=None) -> tuple[Any, Any]:
    """The seeded row's `versions` and `requested` after the upgrade and after the
    downgrade, with `during` run on the upgraded row first, as a deploy's writes."""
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
            if during is not None:
                with engine.begin() as connection:
                    during(connection)
            command.downgrade(config, migration.down_revision)
            downgraded = stored()
        finally:
            engine.dispose()
    return upgraded, downgraded


def test_the_group_migration_keys_lists_by_kind_and_back(database_url):
    """2026-11-17 (orchestrator ruling 5): one real-shaped row up and down; the upgrade
    keeps a queued request (2026-11-18), and the downgrade drops it."""
    upgraded, downgraded = _up_and_down(database_url)

    assert upgraded == (AFTER, [WAITING])
    assert downgraded == (DOWNGRADED, [])


@pytest.mark.parametrize("hour", [1, 9], ids=["group-list-later", "old-shape-later"])
def test_the_downgrade_puts_back_the_later_of_two_lists_for_one_sign_in(
    database_url, hour
):
    """PR 2208 follow-up (4611488196): an outgoing worker that lists LISTER during the
    deploy leaves both shapes at 0.159.3, whose group list LISTER took at hour 2."""
    outgoing = _listed("0.159.3", hour, ["gpt-6.1-sol"])

    def outgoing_lists(connection: sa.Connection) -> None:
        """Store LISTER's list in the per-sign-in shape, as main's sweep writes it."""
        connection.execute(
            sa.text(
                "UPDATE user_cli_models SET versions = jsonb_set(versions,"
                " CAST(:path AS text[]), CAST(:entry AS jsonb))"
                " WHERE user_id = 'grouped' AND harness = 'codex'"
            ),
            {"path": f"{{0.159.3,{LISTER}}}", "entry": json.dumps(outgoing)},
        )

    _, (downgraded, requested) = _up_and_down(database_url, outgoing_lists)

    later = outgoing if hour > 2 else DOWNGRADED["0.159.3"][LISTER]
    assert downgraded == {**DOWNGRADED, "0.159.3": {LISTER: later}}
    assert requested == []
