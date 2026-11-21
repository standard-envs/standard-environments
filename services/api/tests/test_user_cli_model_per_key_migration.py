"""Direct-provider lists upgrade and downgrade without crossing credentials."""

import json

import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "b4e7a20c9d31"
REVISION = "f2a4b6c8d031"
KEY = "51d63db1-0000-4000-8000-0000000000a1"
OTHER = "51d63db1-0000-4000-8000-0000000000a2"


def test_direct_lists_move_only_to_their_live_lister_and_downgrade(database_url):
    """Five direct providers move their live lister's list; CLI groups stay shared."""
    entry = {
        "models": [
            {
                "id": "own-model",
                "harbor_model_name": "openai/own-model",
                "display_name": "own-model",
                "efforts": [],
                "default_effort": None,
            }
        ],
        "listed_at": "2026-11-21T00:00:00+00:00",
        "reason": None,
        "reported_version": None,
        "cause": None,
        "listed_with": KEY,
        "unusable": [],
    }
    request = {
        "kind": "api_key",
        "asked": [KEY],
        "version": "*",
        "requested_at": "2026-11-21T00:00:00+00:00",
        "claimed_until": None,
        "attempts": 0,
    }
    with temporary_migrated_database(database_url, purpose="per-key-migration") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) "
                        "VALUES ('key-owner', 'contributor')"
                    )
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) "
                        "VALUES ('other-owner', 'contributor')"
                    )
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_credentials (credential_id, user_id, "
                        "provider, kind, label, secret_ref, fingerprint, hint, "
                        "revoked_at) VALUES (CAST(:id AS uuid), 'other-owner', "
                        "'openai', 'api_key', "
                        "'old', 'file:other', 'other', 'test', now())"
                    ),
                    {"id": OTHER},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_cli_models (user_id, harness, versions) "
                        "VALUES ('other-owner', 'openai', CAST(:versions AS jsonb))"
                    ),
                    {
                        "versions": json.dumps(
                            {"*": {"api_key": {**entry, "listed_with": OTHER}}}
                        )
                    },
                )
                for index, provider in enumerate(
                    ("anthropic", "cheaperinference", "deepseek", "google", "openai")
                ):
                    credential = (
                        KEY
                        if provider == "openai"
                        else f"51d63db1-0000-4000-8000-{index + 100:012d}"
                    )
                    conn.execute(
                        sa.text(
                            "INSERT INTO user_credentials (credential_id, user_id, "
                            "provider, kind, label, secret_ref, fingerprint, hint) "
                            "VALUES (CAST(:id AS uuid), 'key-owner', "
                            "CAST(:provider AS credential_provider), 'api_key', "
                            ":provider, :ref, :provider, 'test')"
                        ),
                        {
                            "id": credential,
                            "provider": provider,
                            "ref": f"file:{credential}",
                        },
                    )
                    own = {**entry, "listed_with": credential}
                    conn.execute(
                        sa.text(
                            "INSERT INTO user_cli_models "
                            "(user_id, harness, versions, requested) VALUES "
                            "('key-owner', :harness, CAST(:versions AS jsonb), "
                            "CAST(:requests AS jsonb))"
                        ),
                        {
                            "harness": provider,
                            "versions": json.dumps({"*": {"api_key": own}}),
                            "requests": json.dumps(
                                [{**request, "asked": [credential]}]
                            ),
                        },
                    )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_cli_models (user_id, harness, versions) "
                        "VALUES ('key-owner', 'codex', CAST(:versions AS jsonb))"
                    ),
                    {"versions": json.dumps({"*": {"api_key": entry}})},
                )
            command.upgrade(config, REVISION)
            with engine.connect() as conn:
                rows = dict(
                    conn.execute(
                        sa.text(
                            "SELECT harness, versions FROM user_cli_models "
                            "WHERE user_id = 'key-owner'"
                        )
                    ).all()
                )
                requests = conn.scalar(
                    sa.text(
                        "SELECT requested FROM user_cli_models "
                        "WHERE user_id = 'key-owner' AND harness = 'openai'"
                    )
                )
                revoked_versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models "
                        "WHERE user_id = 'other-owner' AND harness = 'openai'"
                    )
                )
            for index, provider in enumerate(
                ("anthropic", "cheaperinference", "deepseek", "google", "openai")
            ):
                credential = (
                    KEY
                    if provider == "openai"
                    else f"51d63db1-0000-4000-8000-{index + 100:012d}"
                )
                assert rows[provider]["*"] == {
                    credential: {**entry, "listed_with": credential}
                }
            assert rows["codex"]["*"] == {"api_key": entry}
            assert requests == [request]
            assert revoked_versions == {}
            command.downgrade(config, BEFORE)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models "
                        "WHERE user_id = 'key-owner' AND harness = 'openai'"
                    )
                )
            assert versions["*"]["api_key"] == entry
        finally:
            engine.dispose()
