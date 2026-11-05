"""Documentation history, migration backfill, and live subjects."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncSession
from test_live_changes import _heard
from test_migrations import _alembic_config

from ge_api.db.schema_revision import ALEMBIC_HEAD
from ge_api.db.tables import User
from ge_api.db.tables.docs import (
    DocComment,
    DocPage,
    DocProposal,
    DocPublication,
    DocRevision,
)
from ge_api.services.live_changes import readable_subjects
from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Principal, Role


def _revision(page_id: UUID, revision_id: UUID) -> sa.Insert:
    """Insert the complete snapshot shape that documentation writers will store."""
    return sa.insert(DocRevision).values(
        id=revision_id,
        page_id=page_id,
        slug="guide",
        title="Guide",
        position=0,
        blocks="[]",
        targets="[]",
        source_refs="[]",
        search_text="Guide",
        created_by="docs-foundation",
    )


def test_docs_migrations_round_trip_from_current_main(database_url: str) -> None:
    """The two migrations add and remove only the docs foundation after main's head."""
    with temporary_migrated_database(database_url, purpose="docs-roundtrip") as url:
        config = _alembic_config(url)
        script = ScriptDirectory.from_config(config)
        assert script.get_heads() == [ALEMBIC_HEAD]
        initial = script.get_revision("8a63de71c502")
        assert initial is not None and initial.down_revision == "738f52e4241a"
        visibility = script.get_revision("09c37f5a812d")
        assert visibility is not None and visibility.down_revision == initial.revision
        command.downgrade(config, "738f52e4241a")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.connect() as connection:
                assert not any(
                    name.startswith("doc_")
                    for name in sa.inspect(connection).get_table_names()
                )
                assert (
                    connection.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_proc WHERE proname IN "
                            "('doc_changes_notify', 'doc_revision_immutable', "
                            "'doc_comment_audience_immutable')"
                        )
                    )
                    == 0
                )
                assert "users" in sa.inspect(connection).get_table_names()
            command.upgrade(config, "head")
            with engine.connect() as connection:
                assert {
                    "doc_pages",
                    "doc_revisions",
                    "doc_publications",
                    "doc_comments",
                    "doc_proposals",
                    "doc_images",
                } <= set(sa.inspect(connection).get_table_names())
        finally:
            engine.dispose()


def test_doc_history_is_immutable_and_pointers_stay_on_their_page(
    database_url: str,
) -> None:
    """Stored snapshots and publication records cannot change or cross page pointers."""
    with temporary_migrated_database(database_url, purpose="docs-history") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        page_id, other_page_id, revision_id = uuid4(), uuid4(), uuid4()
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                connection.execute(
                    sa.insert(DocPage),
                    [
                        {"id": page_id},
                        {"id": other_page_id},
                    ],
                )
                connection.execute(_revision(page_id, revision_id))
                connection.execute(
                    sa.insert(DocPublication).values(
                        revision_id=revision_id,
                        created_by="docs-foundation",
                    )
                )
            for statement in (
                sa.update(DocRevision).values(title="Rewritten"),
                sa.delete(DocRevision),
                sa.update(DocPublication).values(created_at=sa.func.now()),
                sa.delete(DocPublication),
            ):
                with (
                    pytest.raises(sa.exc.DBAPIError, match="immutable"),
                    engine.begin() as connection,
                ):
                    connection.execute(statement)
            for pointer in ("revision_id", "published_revision_id"):
                with (
                    pytest.raises(sa.exc.IntegrityError, match="fk_doc_pages"),
                    engine.begin() as connection,
                ):
                    connection.execute(
                        sa.update(DocPage)
                        .where(DocPage.id == other_page_id)
                        .values({pointer: revision_id})
                    )
            with engine.begin() as connection:
                connection.execute(
                    sa.update(DocPage)
                    .where(
                        DocPage.id == page_id,
                    )
                    .values(revision_id=revision_id, published_revision_id=revision_id)
                )
                assert connection.scalar(sa.select(DocRevision.title)) == "Guide"
                assert (
                    connection.scalar(
                        sa.select(sa.func.count()).select_from(DocPublication)
                    )
                    == 1
                )
        finally:
            engine.dispose()


@pytest.mark.parametrize("kind", ["comment", "proposal"])
def test_contributions_require_their_own_pages_revision(
    database_url: str,
    kind: str,
) -> None:
    """Comments and proposals reject another page's revision but admit owned bases."""
    with temporary_migrated_database(
        database_url, purpose="docs-owned-revision"
    ) as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        page_id, other_page_id, revision_id = uuid4(), uuid4(), uuid4()
        if kind == "comment":
            contribution = sa.insert(DocComment).values(
                revision_id=revision_id,
                body="Anchored",
                author_id="docs-foundation",
            )
            constraint = "fk_doc_comments_owned_revision"
        else:
            contribution = sa.insert(DocProposal).values(
                base_revision_id=revision_id,
                kind="replace",
                blocks="[]",
                author_id="docs-foundation",
            )
            constraint = "fk_doc_proposals_owned_base_revision"
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                connection.execute(
                    sa.insert(DocPage),
                    [
                        {"id": page_id},
                        {"id": other_page_id},
                    ],
                )
                connection.execute(_revision(page_id, revision_id))
                connection.execute(contribution.values(page_id=page_id))
                if kind == "proposal":
                    connection.execute(
                        sa.insert(DocProposal).values(
                            kind="new_page",
                            title="New guide",
                            slug="new-guide",
                            blocks="[]",
                            author_id="docs-foundation",
                        )
                    )
            with (
                pytest.raises(sa.exc.IntegrityError, match=constraint),
                engine.begin() as connection,
            ):
                connection.execute(contribution.values(page_id=other_page_id))
        finally:
            engine.dispose()


def test_comment_audience_backfill_preserves_legacy_threads(database_url: str) -> None:
    """Publication time sets root visibility; replies keep their root's audience."""
    with temporary_migrated_database(database_url, purpose="docs-audience") as url:
        config = _alembic_config(url)
        command.downgrade(config, "8a63de71c502")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        page_id, revision_id, draft_id = uuid4(), uuid4(), uuid4()
        private_id, public_id, at_id, private_reply, public_reply, draft_comment = (
            uuid4() for _ in range(6)
        )
        published_at = datetime(2026, 11, 5, 12, tzinfo=UTC)
        before, after = (
            published_at - timedelta(hours=1),
            published_at + timedelta(hours=1),
        )
        rows = [
            {
                "id": comment_id,
                "page": page_id,
                "revision": revision,
                "body": str(comment_id),
                "parent": parent,
                "created": created,
            }
            for comment_id, revision, parent, created in (
                (private_id, revision_id, None, before),
                (public_id, revision_id, None, after),
                (at_id, revision_id, None, published_at),
                (private_reply, revision_id, private_id, after),
                (public_reply, revision_id, public_id, after),
                (draft_comment, draft_id, None, after),
            )
        ]
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                connection.execute(sa.insert(DocPage).values(id=page_id))
                connection.execute(_revision(page_id, revision_id))
                connection.execute(_revision(page_id, draft_id))
                connection.execute(
                    sa.insert(DocPublication).values(
                        revision_id=revision_id,
                        created_by="docs-foundation",
                        created_at=published_at,
                    )
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO doc_comments (id, page_id, revision_id, body, "
                        "parent_id, resolved, author_id, created_at) VALUES "
                        "(:id, :page, :revision, :body, :parent, false, "
                        "'docs-foundation', :created)"
                    ),
                    rows,
                )
            expected = {
                private_id: False,
                public_id: True,
                at_id: True,
                private_reply: False,
                public_reply: True,
                draft_comment: False,
            }
            for _ in range(2):
                command.upgrade(config, "head")
                with engine.connect() as connection:
                    assert {
                        comment_id: public
                        for comment_id, public in connection.execute(
                            sa.select(DocComment.id, DocComment.public)
                        )
                    } == expected
                    assert {
                        comment_id: body
                        for comment_id, body in connection.execute(
                            sa.select(DocComment.id, DocComment.body)
                        )
                    } == {row["id"]: row["body"] for row in rows}
                with (
                    pytest.raises(sa.exc.DBAPIError, match="audience is immutable"),
                    engine.begin() as connection,
                ):
                    connection.execute(
                        sa.update(DocComment)
                        .where(
                            DocComment.id == private_id,
                        )
                        .values(public=True)
                    )
                command.downgrade(config, "8a63de71c502")
            command.upgrade(config, "head")
            with engine.begin() as connection:
                new_id = connection.scalar(
                    sa.text(
                        "INSERT INTO doc_comments (id, page_id, revision_id, body, "
                        "resolved, author_id) VALUES (:id, :page, :revision, "
                        "'Private', false, 'docs-foundation') RETURNING id"
                    ),
                    {"id": uuid4(), "page": page_id, "revision": revision_id},
                )
                assert (
                    connection.scalar(
                        sa.select(DocComment.public).where(
                            DocComment.id == new_id,
                        )
                    )
                    is False
                )
                connection.execute(
                    sa.update(DocComment)
                    .where(
                        DocComment.id == private_id,
                    )
                    .values(resolved=True)
                )
        finally:
            engine.dispose()


async def test_doc_notifications_wait_for_commit_and_preserve_audience(
    isolated_engine,
) -> None:
    """Only committed publication and public contributions also wake readers."""
    page_id, revision_id, comment_id = uuid4(), uuid4(), uuid4()
    async with isolated_engine.begin() as connection:
        await connection.execute(
            sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
        )
    async with _heard(isolated_engine) as heard:
        async with isolated_engine.connect() as connection:
            transaction = await connection.begin()
            await connection.execute(sa.insert(DocPage).values(id=uuid4()))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(heard.get(), 0.1)
            await transaction.rollback()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(heard.get(), 0.1)
        async with isolated_engine.begin() as connection:
            await connection.execute(sa.insert(DocPage).values(id=page_id))
            await connection.execute(_revision(page_id, revision_id))
            await connection.execute(
                sa.update(DocPage)
                .where(
                    DocPage.id == page_id,
                )
                .values(revision_id=revision_id)
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with isolated_engine.begin() as connection:
            await connection.execute(
                sa.insert(DocComment).values(
                    id=comment_id,
                    page_id=page_id,
                    revision_id=revision_id,
                    body="Draft thread",
                    author_id="docs-foundation",
                )
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        async with isolated_engine.begin() as connection:
            await connection.execute(
                sa.insert(DocPublication).values(
                    revision_id=revision_id,
                    created_by="docs-foundation",
                )
            )
            await connection.execute(
                sa.update(DocPage)
                .where(
                    DocPage.id == page_id,
                )
                .values(published_revision_id=revision_id)
            )
        assert {await asyncio.wait_for(heard.get(), 5) for _ in range(2)} == {
            "docs",
            "docs_drafts",
        }
        async with isolated_engine.begin() as connection:
            await connection.execute(
                sa.update(DocComment)
                .where(
                    DocComment.id == comment_id,
                )
                .values(resolved=True)
            )
        assert await asyncio.wait_for(heard.get(), 5) == "docs_drafts"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with isolated_engine.begin() as connection:
            await connection.execute(
                sa.insert(DocComment).values(
                    page_id=page_id,
                    revision_id=revision_id,
                    public=True,
                    body="Published thread",
                    author_id="docs-foundation",
                )
            )
        assert {await asyncio.wait_for(heard.get(), 5) for _ in range(2)} == {
            "docs",
            "docs_drafts",
        }

        for public in (False, True):
            async with isolated_engine.begin() as connection:
                await connection.execute(
                    sa.insert(DocProposal).values(
                        page_id=page_id,
                        base_revision_id=revision_id,
                        kind="replace",
                        blocks="[]",
                        public=public,
                        author_id="docs-foundation",
                    )
                )
            expected = {"docs", "docs_drafts"} if public else {"docs_drafts"}
            assert {
                await asyncio.wait_for(heard.get(), 5) for _ in expected
            } == expected
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(heard.get(), 0.1)


@pytest.mark.parametrize("role", list(Role))
async def test_docs_draft_subject_is_operator_only(role: Role) -> None:
    """Admin and Dev hear draft changes; every role hears publications."""
    principal = Principal(user_id="docs-subjects", role=role)
    async with AsyncSession() as session:
        assert await readable_subjects(
            session,
            principal,
            ("docs", "docs_drafts", "docs:key", "docs_drafts:key"),
        ) == ({"docs", "docs_drafts"} if principal.is_admin else {"docs"})
