"""Direct-provider lists upgrade and downgrade without crossing credentials."""

import json

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.testing import temporary_migrated_database

BEFORE = "b4e7a20c9d31"
REVISION = "f2a4b6c8d031"
KEY = "51d63db1-0000-4000-8000-0000000000a1"
OTHER = "51d63db1-0000-4000-8000-0000000000a2"


def _seed_migration_owner(conn, owner, versions):
    """Write a live OpenAI key and its listing in the historical schema."""
    conn.execute(
        sa.text("INSERT INTO users (user_id, role) VALUES (:owner, 'contributor')"),
        {"owner": owner},
    )
    conn.execute(
        sa.text(
            "INSERT INTO user_credentials (credential_id,user_id,provider,kind,"
            "label,secret_ref,fingerprint,hint) VALUES (CAST(:id AS uuid),:owner,"
            "'openai','api_key','key','file:key','fp','test')"
        ),
        {"id": KEY, "owner": owner},
    )
    conn.execute(
        sa.text(
            "INSERT INTO user_cli_models (user_id,harness,versions) "
            "VALUES (:owner,'openai',CAST(:versions AS jsonb))"
        ),
        {"owner": owner, "versions": json.dumps(versions)},
    )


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


# Review (PR 2579): each case runs on a fresh migrated database and also checks
# the other owners, so one case cannot hide another owner's migration failure.
@pytest.mark.parametrize(
    "case",
    ["lister", "fields", "chronology", "chronology_refused", "downgrade_ambiguous"],
)
def test_direct_refusals_survive_upgrade_and_downgrade(database_url, case):
    """Mixed and failed-only legacy entries retain each live key's refusal."""
    a = "51d63db1-0000-4000-8000-0000000000b1"
    b = "51d63db1-0000-4000-8000-0000000000b2"
    good = {
        "models": [
            {
                "id": "own-model",
                "harbor_model_name": "openai/own-model",
                "display_name": "own-model",
                "efforts": [],
                "default_effort": None,
            }
        ],
        "listed_at": "2026-11-20T00:00:00+00:00",
        "reason": None,
        "reported_version": None,
        "cause": None,
        "listed_with": b,
        "unusable": [a],
    }
    failed = {
        **good,
        "models": [],
        "listed_with": None,
        "reason": "credential_unusable",
    }
    newer = {
        **good,
        "listed_at": "2026-11-21T00:00:00+00:00",
        "listed_with": a,
        "unusable": [],
    }
    with temporary_migrated_database(database_url, purpose="per-key-refusal") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                for index, (owner, entry, with_newer) in enumerate(
                    (
                        ("mixed", good, False),
                        ("failed", failed, False),
                        ("newer", good, True),
                        (
                            "self_refused",
                            {
                                **good,
                                "checked_at": "2026-11-22T00:00:00+00:00",
                                "checked_version": "*",
                            },
                            False,
                        ),
                        (
                            "chronology",
                            {
                                **good,
                                "checked_at": "2026-11-22T00:00:00+00:00",
                                "checked_version": "*",
                            },
                            False,
                        ),
                        (
                            "chronology_refused",
                            {
                                **good,
                                "checked_at": "2026-11-22T00:00:00+00:00",
                                "checked_version": "*",
                            },
                            False,
                        ),
                    )
                ):
                    conn.execute(
                        sa.text(
                            "INSERT INTO users (user_id, role) "
                            "VALUES (:u, 'contributor')"
                        ),
                        {"u": owner},
                    )
                    ids = (
                        [a, b]
                        if index == 0
                        else [
                            f"51d63db1-0000-4000-800{index}-0000000000b1",
                            f"51d63db1-0000-4000-800{index}-0000000000b2",
                        ]
                    )
                    for key in ids:
                        conn.execute(
                            sa.text(
                                "INSERT INTO user_credentials "
                                "(credential_id,user_id,provider,kind,label,"
                                "secret_ref,fingerprint,hint) "
                                "VALUES (CAST(:id AS uuid),:u,'openai','api_key',"
                                ":id,:id,:id,'test')"
                            ),
                            {"id": key, "u": owner},
                        )
                    old = {
                        **entry,
                        "listed_with": ids[1] if entry["listed_with"] else None,
                        "unusable": [ids[0]],
                    }
                    if owner in ("self_refused", "chronology_refused"):
                        old["unusable"] = ids
                    groups = {"api_key": old}
                    if with_newer:
                        groups[ids[0]] = {**newer, "listed_with": ids[0]}
                    if owner in ("chronology", "chronology_refused"):
                        groups[ids[1]] = {
                            **newer,
                            "listed_with": ids[1],
                            "models": [{**good["models"][0], "id": "newer-model"}],
                        }
                    conn.execute(
                        sa.text(
                            "INSERT INTO user_cli_models (user_id,harness,versions) "
                            "VALUES (:u,'openai',CAST(:versions AS jsonb))"
                        ),
                        {"u": owner, "versions": json.dumps({"*": groups})},
                    )
            command.upgrade(config, REVISION)
            with engine.connect() as conn:
                rows = dict(
                    conn.execute(
                        sa.text(
                            "SELECT user_id,versions FROM user_cli_models "
                            "WHERE user_id IN "
                            "('mixed','failed','newer','self_refused','chronology',"
                            "'chronology_refused')"
                        )
                    ).all()
                )
            mixed = rows["mixed"]["*"]
            assert mixed[b]["models"] == good["models"]
            assert mixed[a]["models"] == []
            assert mixed[a]["unusable"] == [a]
            failed_key = "51d63db1-0000-4000-8001-0000000000b1"
            assert rows["failed"]["*"][failed_key]["unusable"] == [failed_key]
            newer_key = "51d63db1-0000-4000-8002-0000000000b1"
            assert rows["newer"]["*"][newer_key]["models"] == good["models"]
            assert rows["newer"]["*"][newer_key]["unusable"] == []
            refused_other = "51d63db1-0000-4000-8003-0000000000b1"
            refused_lister = "51d63db1-0000-4000-8003-0000000000b2"
            if case == "lister":
                assert rows["self_refused"]["*"][refused_lister]["unusable"] == [
                    refused_lister
                ]
            if case == "fields":
                refusal = rows["self_refused"]["*"][refused_other]
                assert refusal["models"] == [] and refusal["listed_with"] is None
                assert "checked_version" not in refusal and "checked_at" not in refusal
            if case == "chronology":
                newer_lister = "51d63db1-0000-4000-8004-0000000000b2"
                assert (
                    rows["chronology"]["*"][newer_lister]["models"][0]["id"]
                    == "newer-model"
                )
            if case == "chronology_refused":
                newer_lister = "51d63db1-0000-4000-8005-0000000000b2"
                entry = rows["chronology_refused"]["*"][newer_lister]
                assert entry["models"][0]["id"] == "newer-model"
                assert entry["unusable"] == []
                assert "api_key" in rows["chronology_refused"]["*"]
            import asyncio
            from uuid import UUID

            from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

            from ge_api.db.tables import UserCredential
            from ge_api.services.model_catalogs import user_listed_catalog
            from ge_core.models.model_providers import MODEL_PROVIDERS

            async def read_lister():
                """Read the migrated lister through the real account reader."""
                async_engine = create_async_engine(url)
                try:
                    async with async_sessionmaker(async_engine)() as session:
                        credential = await session.get(
                            UserCredential, UUID(refused_lister)
                        )
                        return await user_listed_catalog(
                            session, MODEL_PROVIDERS["openai"], credential, version=None
                        )
                finally:
                    await async_engine.dispose()

            assert asyncio.run(read_lister()).reason == "credential_unusable"
            if case == "downgrade_ambiguous":
                # An old worker rechecked another key after this key's success.
                legacy = {
                    **good,
                    "listed_with": "51d63db1-0000-4000-8002-0000000000b2",
                    "unusable": [newer_key],
                    "checked_at": "2026-11-22T00:00:00+00:00",
                    "checked_version": "*",
                }
                with engine.begin() as conn:
                    versions = conn.scalar(
                        sa.text(
                            "SELECT versions FROM user_cli_models WHERE user_id='newer'"
                        )
                    )
                    versions["*"]["api_key"] = legacy
                    conn.execute(
                        sa.text(
                            "UPDATE user_cli_models SET versions=CAST(:v AS jsonb) "
                            "WHERE user_id='newer'"
                        ),
                        {"v": json.dumps(versions)},
                    )
            command.downgrade(config, BEFORE)
            with engine.connect() as conn:
                rows = dict(
                    conn.execute(
                        sa.text(
                            "SELECT user_id,versions FROM user_cli_models "
                            "WHERE user_id IN "
                            "('mixed','failed','newer','self_refused','chronology',"
                            "'chronology_refused')"
                        )
                    ).all()
                )
            assert rows["mixed"]["*"]["api_key"]["unusable"] == [a]
            assert rows["failed"]["*"]["api_key"]["unusable"] == [failed_key]
            assert rows["newer"]["*"]["api_key"]["unusable"] == []
        finally:
            engine.dispose()


def test_retained_legacy_evidence_requeues_once_and_downgrades(database_url):
    """A newer shared recheck schedules the authoritative key verdict exactly once."""
    import asyncio
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.services.user_cli_models import (
        ListingGroup,
        read_listing,
        record_listing,
        request_unlisted_groups,
    )
    from ge_core.models.credential import CredentialKind

    now = datetime.now(UTC)
    model = {
        "id": "newer-model",
        "harbor_model_name": "openai/newer-model",
        "display_name": "newer-model",
        "efforts": [],
        "default_effort": None,
    }
    own = {
        "models": [model],
        "listed_at": (now - timedelta(days=2)).isoformat(),
        "reason": None,
        "reported_version": None,
        "cause": None,
        "listed_with": KEY,
        "unusable": [],
    }
    legacy = {
        **own,
        "listed_at": (now - timedelta(days=3)).isoformat(),
        "checked_at": (now - timedelta(days=1)).isoformat(),
        "checked_version": "*",
        "unusable": [KEY],
    }
    with temporary_migrated_database(database_url, purpose="per-key-reupgrade") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) "
                        "VALUES ('resume', 'contributor')"
                    )
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_credentials "
                        "(credential_id,user_id,provider,kind,label,secret_ref,"
                        "fingerprint,hint) VALUES "
                        "(CAST(:id AS uuid),'resume','openai','api_key',"
                        "'key','file:key','fp','test')"
                    ),
                    {"id": KEY},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_cli_models (user_id,harness,versions) "
                        "VALUES ('resume','openai',CAST(:v AS jsonb))"
                    ),
                    {"v": json.dumps({"*": {KEY: own, "api_key": legacy}})},
                )
            command.upgrade(config, REVISION)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models WHERE user_id='resume'"
                    )
                )
            assert versions["*"][KEY] == own
            assert versions["*"]["api_key"] == legacy

            async def run_start_pass():
                """Run the real start pass, complete the queued listing, then rerun."""
                async_engine = create_async_engine(url)
                try:
                    async with async_sessionmaker(async_engine)() as session:
                        assert (
                            await request_unlisted_groups(
                                session, baked={"openai": "*"}
                            )
                            == 1
                        )
                        row = await read_listing(
                            session, user_id="resume", harness="openai"
                        )
                        assert [r["sign_in"] for r in row.requested] == [KEY]
                        await record_listing(
                            session,
                            group=ListingGroup(
                                user_id="resume",
                                harness="openai",
                                kind=CredentialKind.API_KEY,
                                sign_in=UUID(KEY),
                            ),
                            version="*",
                            models=[model],
                            reason=None,
                            reported_version=None,
                            listed_with=UUID(KEY),
                        )
                        assert (
                            await request_unlisted_groups(
                                session, baked={"openai": "*"}
                            )
                            == 0
                        )
                        await session.commit()
                finally:
                    await async_engine.dispose()

            asyncio.run(run_start_pass())
            command.downgrade(config, BEFORE)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models WHERE user_id='resume'"
                    )
                )
            assert versions["*"]["api_key"]["models"] == [model]
            assert versions["*"]["api_key"]["unusable"] == []
        finally:
            engine.dispose()


@pytest.mark.parametrize(
    ("reason", "keeps_own"),
    [
        ("invalid_response", True),
        ("provider_timeout", False),
        ("response_too_large", False),
    ],
)
def test_per_key_status_decides_if_legacy_can_fill_it(database_url, reason, keeps_own):
    """A definite empty result wins; a transient failure lets legacy fill the key."""
    legacy = {
        "models": [{"id": "legacy"}],
        "listed_at": "2026-11-18T00:00:00+00:00",
        "reason": None,
        "reported_version": None,
        "cause": None,
        "listed_with": KEY,
        "unusable": [],
    }
    own = {
        **legacy,
        "models": [],
        "reason": reason,
        "listed_at": "2026-11-19T00:00:00+00:00",
    }
    with temporary_migrated_database(database_url, purpose="per-key-status") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                conn.execute(
                    sa.text(
                        "INSERT INTO users (user_id,role) "
                        "VALUES ('status-owner','contributor')"
                    )
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_credentials "
                        "(credential_id,user_id,provider,kind,label,secret_ref,"
                        "fingerprint,hint) VALUES "
                        "(CAST(:id AS uuid),'status-owner','openai','api_key',"
                        "'key','file:key','fp','test')"
                    ),
                    {"id": KEY},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_cli_models (user_id,harness,versions) "
                        "VALUES ('status-owner','openai',CAST(:v AS jsonb))"
                    ),
                    {"v": json.dumps({"*": {KEY: own, "api_key": legacy}})},
                )
            command.upgrade(config, REVISION)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models "
                        "WHERE user_id='status-owner'"
                    )
                )
            assert versions["*"][KEY] == (own if keeps_own else legacy)
            assert ("api_key" in versions["*"]) is keeps_own
        finally:
            engine.dispose()


def test_a_timeout_after_refusal_does_not_erase_the_keys_verdict(database_url):
    """A transient recheck cannot clear a key's recorded refusal across migration."""
    import asyncio
    from uuid import UUID

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.services.user_cli_models import (
        ListingGroup,
        read_listing,
        record_listing,
    )
    from ge_core.models.credential import CredentialKind

    legacy = {
        "models": [{"id": "legacy"}],
        "listed_at": "2026-11-18T00:00:00+00:00",
        "reason": None,
        "reported_version": None,
        "cause": None,
        "listed_with": KEY,
        "unusable": [],
    }
    with temporary_migrated_database(
        database_url, purpose="per-key-carried-refusal"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                _seed_migration_owner(conn, "refusal-owner", {"*": {"api_key": legacy}})

            async def record_results():
                """Record the refusal and timeout through the production writer."""
                async_engine = create_async_engine(url)
                try:
                    async with async_sessionmaker(async_engine)() as session:
                        group = ListingGroup(
                            user_id="refusal-owner",
                            harness="openai",
                            kind=CredentialKind.API_KEY,
                            sign_in=UUID(KEY),
                        )
                        await record_listing(
                            session,
                            group=group,
                            version="*",
                            models=[],
                            reason="credential_unusable",
                            reported_version=None,
                            refused=[UUID(KEY)],
                        )
                        await record_listing(
                            session,
                            group=group,
                            version="*",
                            models=[],
                            reason="provider_timeout",
                            reported_version=None,
                        )
                        row = await read_listing(
                            session, user_id="refusal-owner", harness="openai"
                        )
                        own = row.versions["*"][KEY]
                        assert own["reason"] == "provider_timeout" and own[
                            "unusable"
                        ] == [KEY]
                        await session.commit()
                        return own
                finally:
                    await async_engine.dispose()

            before = asyncio.run(record_results())
            command.upgrade(config, REVISION)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models "
                        "WHERE user_id='refusal-owner'"
                    )
                )
            assert versions["*"][KEY] == before

            async def read_catalog():
                """Read the migrated entry through the same reader used by the API."""
                from ge_api.db.tables import UserCredential
                from ge_api.services.model_catalogs import user_listed_catalog
                from ge_core.models.model_providers import MODEL_PROVIDERS

                async_engine = create_async_engine(url)
                try:
                    async with async_sessionmaker(async_engine)() as session:
                        credential = await session.get(UserCredential, UUID(KEY))
                        return await user_listed_catalog(
                            session, MODEL_PROVIDERS["openai"], credential, version=None
                        )
                finally:
                    await async_engine.dispose()

            catalog = asyncio.run(read_catalog())
            assert catalog.reason == "credential_unusable"
            assert catalog.models == ()
            command.downgrade(config, BEFORE)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models "
                        "WHERE user_id='refusal-owner'"
                    )
                )
            assert versions["*"]["api_key"]["unusable"] == [KEY]
        finally:
            engine.dispose()


@pytest.mark.parametrize(
    ("reason", "unusable", "expected"),
    [
        ("provider_timeout", [KEY], True),
        ("provider_timeout", [], False),
        ("credential_unusable", [KEY], True),
        (None, [], False),
    ],
)
def test_migration_and_reader_agree_on_explicit_own_refusal(reason, unusable, expected):
    """Migration and reader recognize the same key's persisted refusal."""
    import importlib.util
    from pathlib import Path

    from ge_api.services.user_cli_models import unusable_sign_ins

    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261121_user_cli_models_per_key.py"
    )
    spec = importlib.util.spec_from_file_location("per_key_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    entry = {
        "reason": reason,
        "unusable": unusable,
        "listed_at": "2026-11-18T00:00:00+00:00",
    }
    assert migration._own_refusal(entry, KEY) is expected
    assert (KEY in unusable_sign_ins({"*": {KEY: entry}}, KEY)) is expected


def test_upgrade_scope_survives_a_later_registry_removal(database_url, monkeypatch):
    """A later provider-registry edit cannot change this historical migration."""
    import ge_core.cli_listing as listings

    legacy = {
        "models": [{"id": "legacy"}],
        "listed_at": "2026-11-18T00:00:00+00:00",
        "reason": None,
        "reported_version": None,
        "cause": None,
        "listed_with": KEY,
        "unusable": [],
    }
    with temporary_migrated_database(database_url, purpose="per-key-registry") as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                _seed_migration_owner(
                    conn, "registry-owner", {"*": {"api_key": legacy}}
                )

            monkeypatch.setattr(
                listings,
                "LISTING_ROWS",
                {
                    name: row
                    for name, row in listings.LISTING_ROWS.items()
                    if name != "openai"
                },
            )
            command.upgrade(config, REVISION)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models "
                        "WHERE user_id='registry-owner'"
                    )
                )
            assert versions["*"] == {KEY: legacy}
        finally:
            engine.dispose()


def test_upgrade_scope_survives_a_later_status_removal(database_url, monkeypatch):
    """The old migration recognizes its definite status after a runtime rename."""
    from enum import StrEnum

    import ge_core.ports.model_gateway as gateway

    class LaterReason(StrEnum):
        """A later runtime with no invalid_response member."""

        PROVIDER_TIMEOUT = "provider_timeout"

        @property
        def transient(self):
            """This later status is transient."""
            return True

    legacy = {
        "models": [{"id": "legacy"}],
        "listed_at": "2026-11-18T00:00:00+00:00",
        "reason": None,
        "reported_version": None,
        "cause": None,
        "listed_with": KEY,
        "unusable": [],
    }
    own = {**legacy, "models": [], "reason": "invalid_response"}
    with temporary_migrated_database(
        database_url, purpose="per-key-status-registry"
    ) as url:
        config = _alembic_config(url)
        command.downgrade(config, BEFORE)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as conn:
                _seed_migration_owner(
                    conn, "status-registry-owner", {"*": {KEY: own, "api_key": legacy}}
                )

            monkeypatch.setattr(gateway, "CatalogUnavailableReason", LaterReason)
            command.upgrade(config, REVISION)
            with engine.connect() as conn:
                versions = conn.scalar(
                    sa.text(
                        "SELECT versions FROM user_cli_models "
                        "WHERE user_id='status-registry-owner'"
                    )
                )
            assert versions["*"][KEY] == own
        finally:
            engine.dispose()


def test_migration_does_not_import_runtime_listing_or_status_registries():
    """A historical data rewrite does not depend on mutable runtime registries."""
    import ast
    from pathlib import Path

    path = (
        Path(__file__).parents[1]
        / "migrations/versions/20261121_user_cli_models_per_key.py"
    )
    imported = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    forbidden = (
        "ge_core.cli_listing",
        "ge_core.models.model_providers",
        "ge_core.ports.model_gateway",
    )
    assert not any(
        name == part or name.startswith(f"{part}.")
        for name in imported
        for part in forbidden
    )
