"""Documentation history, stored discussion audiences, and live subjects."""

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from test_live_changes import _heard
from test_migrations import _alembic_config

from ge_api.db.schema_revision import alembic_head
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
    """The migration adds and removes only the docs foundation after main's head."""
    with temporary_migrated_database(database_url, purpose="docs-roundtrip") as url:
        config = _alembic_config(url)
        script = ScriptDirectory.from_config(config)
        assert script.get_heads() == [alembic_head()]
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
            command.downgrade(config, "acc71bf3f720")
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
                assert connection.scalar(sa.select(User.user_id)) == "docs-foundation"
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
                assert connection.scalar(sa.select(User.user_id)) == "docs-foundation"
        finally:
            engine.dispose()


def test_snapshot_text_requires_json_arrays(database_url: str) -> None:
    """Reject malformed and non-array snapshots without changing their text encoding."""
    with temporary_migrated_database(database_url, purpose="docs-json-arrays") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        page = uuid4()
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                connection.execute(sa.insert(DocPage).values(id=page))
                connection.execute(
                    _revision(page, uuid4()).values(blocks='[ {"type": "paragraph"} ]')
                )
                connection.execute(
                    sa.insert(DocProposal).values(
                        kind="new_page",
                        blocks='[ {"type": "paragraph"} ]',
                        author_id="docs-foundation",
                    )
                )
            for model, column in (
                (DocRevision, "blocks"),
                (DocRevision, "targets"),
                (DocRevision, "source_refs"),
                (DocProposal, "blocks"),
            ):
                for invalid, sqlstate in (
                    ("[", "22P02"),
                    ('{"type":"paragraph"}', "23514"),
                    ("null", "23514"),
                    ("1", "23514"),
                ):
                    statement = (
                        _revision(page, uuid4()).values({column: invalid})
                        if model is DocRevision
                        else sa.insert(DocProposal).values(
                            kind="new_page", blocks=invalid, author_id="docs-foundation"
                        )
                    )
                    with (
                        pytest.raises(sa.exc.DBAPIError) as error,
                        engine.begin() as connection,
                    ):
                        connection.execute(statement)
                    assert error.value.orig.sqlstate == sqlstate
                    if sqlstate == "23514":
                        assert error.value.orig.diag.constraint_name == (
                            f"ck_{model.__tablename__}_{column}_array"
                        )
            with engine.connect() as connection:
                assert (
                    connection.scalar(sa.select(DocRevision.blocks))
                    == '[ {"type": "paragraph"} ]'
                )
                assert (
                    connection.scalar(sa.select(DocProposal.blocks))
                    == '[ {"type": "paragraph"} ]'
                )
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


def test_comment_audiences_preserve_nested_threads_after_publication(
    database_url: str,
) -> None:
    """Nested threads keep their audience through publication and permitted edits."""
    with temporary_migrated_database(database_url, purpose="docs-audience") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        page, revision = uuid4(), uuid4()
        private = [uuid4() for _ in range(3)]
        public = [uuid4() for _ in range(3)]
        comment = sa.text(
            "INSERT INTO doc_comments (id, page_id, revision_id, body, parent_id, "
            "resolved, author_id) VALUES (:id, :page, :revision, :body, :parent, "
            "false, 'docs-foundation')"
        )
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                connection.execute(sa.insert(DocPage).values(id=page))
                connection.execute(_revision(page, revision))
                for index, comment_id in enumerate(private):
                    connection.execute(
                        comment,
                        {
                            "id": comment_id,
                            "page": page,
                            "revision": revision,
                            "body": str(comment_id),
                            "parent": private[index - 1] if index else None,
                        },
                    )
                connection.execute(
                    sa.insert(DocPublication).values(
                        revision_id=revision, created_by="docs-foundation"
                    )
                )
                connection.execute(
                    sa.update(DocPage)
                    .where(DocPage.id == page)
                    .values(published_revision_id=revision)
                )
                for index, comment_id in enumerate(public):
                    connection.execute(
                        sa.insert(DocComment).values(
                            id=comment_id,
                            page_id=page,
                            revision_id=revision,
                            parent_id=public[index - 1] if index else None,
                            body=str(comment_id),
                            public=True,
                            author_id="docs-foundation",
                        )
                    )
                default_private = uuid4()
                connection.execute(
                    comment,
                    {
                        "id": default_private,
                        "page": page,
                        "revision": revision,
                        "body": str(default_private),
                        "parent": None,
                    },
                )
                connection.execute(
                    sa.update(DocComment)
                    .where(DocComment.id == private[0])
                    .values(body="Edited", resolved=True)
                )
            expected = {
                comment_id: False for comment_id in [*private, default_private]
            } | {comment_id: True for comment_id in public}
            with engine.connect() as connection:
                audiences = connection.execute(
                    sa.select(DocComment.id, DocComment.public)
                )
                assert {
                    comment_id: audience for comment_id, audience in audiences
                } == expected
                bodies = connection.execute(sa.select(DocComment.id, DocComment.body))
                assert {comment_id: body for comment_id, body in bodies} == {
                    comment_id: "Edited"
                    if comment_id == private[0]
                    else str(comment_id)
                    for comment_id in expected
                }
                assert (
                    connection.scalar(
                        sa.select(DocComment.resolved).where(
                            DocComment.id == private[0]
                        )
                    )
                    is True
                )
                assert (
                    connection.scalar(sa.select(DocPage.published_revision_id))
                    == revision
                )
            for root in (private[0], public[0]):
                with (
                    pytest.raises(sa.exc.DBAPIError, match="audience is immutable"),
                    engine.begin() as connection,
                ):
                    connection.execute(
                        sa.update(DocComment)
                        .where(DocComment.id == root)
                        .values(public=not expected[root])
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

        async with isolated_engine.begin() as connection:
            await connection.execute(
                sa.update(DocPage)
                .where(DocPage.id == page_id)
                .values(published_revision_id=None)
            )
        assert {await asyncio.wait_for(heard.get(), 5) for _ in range(2)} == {
            "docs",
            "docs_drafts",
        }
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(heard.get(), 0.1)
        async with isolated_engine.connect() as connection:
            assert (
                await connection.scalar(sa.select(DocPage.published_revision_id))
                is None
            )
            assert (
                await connection.scalar(sa.select(DocPublication.revision_id))
                == revision_id
            )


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


@pytest.mark.parametrize(
    "invalid",
    [
        "unpublished",
        "parent_page",
        "parent_revision",
        "parent_audience",
        "page_only",
        "base_only",
        "accepted_page",
        "replace_without_base",
        "new_page_with_base",
    ],
)
def test_doc_review_integrity(database_url: str, invalid: str) -> None:
    """Reject incomplete history and cross-thread references; admit valid writes."""
    with temporary_migrated_database(database_url, purpose="docs-integrity") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        page, other_page, revision, later, other_revision, parent = (
            uuid4() for _ in range(6)
        )
        comment = sa.insert(DocComment).values(
            page_id=page,
            revision_id=revision,
            parent_id=parent,
            body="Reply",
            public=True,
            author_id="docs-foundation",
        )
        proposal = sa.insert(DocProposal).values(
            page_id=page,
            base_revision_id=revision,
            kind="replace",
            target_block_id="intro",
            blocks="[]",
            author_id="docs-foundation",
        )
        statement = {
            "unpublished": sa.update(DocPage)
            .where(DocPage.id == page)
            .values(published_revision_id=later),
            "parent_page": comment.values(
                page_id=other_page, revision_id=other_revision
            ),
            "parent_revision": comment.values(revision_id=later),
            "parent_audience": comment.values(public=False),
            "page_only": proposal.values(base_revision_id=None),
            "base_only": proposal.values(page_id=None),
            "accepted_page": proposal.values(
                status="accepted", accepted_revision_id=other_revision
            ),
            "replace_without_base": proposal.values(
                page_id=None, base_revision_id=None
            ),
            "new_page_with_base": proposal.values(kind="new_page"),
        }[invalid]
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                connection.execute(
                    sa.insert(DocPage), [{"id": page}, {"id": other_page}]
                )
                for owner, snapshot in (
                    (page, revision),
                    (page, later),
                    (other_page, other_revision),
                ):
                    connection.execute(_revision(owner, snapshot))
                connection.execute(
                    sa.insert(DocPublication).values(
                        revision_id=revision, created_by="docs-foundation"
                    )
                )
                connection.execute(comment.values(id=parent, parent_id=None))
                connection.execute(comment)
                connection.execute(
                    proposal.values(status="accepted", accepted_revision_id=later)
                )
                connection.execute(proposal.values(kind="insert"))
                connection.execute(
                    proposal.values(
                        page_id=None,
                        base_revision_id=None,
                        kind="new_page",
                        target_block_id=None,
                        title="New guide",
                        slug="new-guide",
                        status="accepted",
                        accepted_revision_id=other_revision,
                    )
                )
            constraint = (
                "fk_doc_pages_publication"
                if invalid == "unpublished"
                else "fk_doc_comments_parent_thread"
                if invalid.startswith("parent_")
                else "fk_doc_proposals_owned_accepted_revision"
                if invalid == "accepted_page"
                else "ck_doc_proposals_kind_base"
            )
            with (
                pytest.raises(sa.exc.IntegrityError, match=constraint),
                engine.begin() as connection,
            ):
                connection.execute(statement)
            with engine.begin() as connection:
                connection.execute(
                    sa.update(DocPage)
                    .where(DocPage.id == page)
                    .values(published_revision_id=later)
                )
                connection.execute(
                    sa.insert(DocPublication).values(
                        revision_id=later, created_by="docs-foundation"
                    )
                )
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.select(DocPage.published_revision_id).where(
                            DocPage.id == page
                        )
                    )
                    == later
                )
        finally:
            engine.dispose()


@pytest.mark.parametrize("write", ["insert", "update"])
@pytest.mark.parametrize(
    "status,has_result,decision_note,constraint",
    [
        ("archived", False, None, "ck_doc_proposals_status"),
        ("accepted", False, None, "ck_doc_proposals_accepted_result"),
        ("pending", True, None, "ck_doc_proposals_accepted_result"),
        ("rejected", True, "Out of scope", "ck_doc_proposals_accepted_result"),
        ("rejected", False, None, "ck_doc_proposals_rejected_reason"),
        ("rejected", False, "", "ck_doc_proposals_rejected_reason"),
        ("rejected", False, " \t\n ", "ck_doc_proposals_rejected_reason"),
    ],
)
def test_proposal_decisions_require_their_outcome(
    database_url: str,
    write: str,
    status: str,
    has_result: bool,
    decision_note: str | None,
    constraint: str,
) -> None:
    """Proposal decisions require an accepted result or a nonblank rejection reason."""
    with temporary_migrated_database(database_url, purpose="docs-decisions") as url:
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        page, other_page, revision, result, new_result, pending = (
            uuid4() for _ in range(6)
        )
        proposal = sa.insert(DocProposal).values(
            page_id=page,
            base_revision_id=revision,
            kind="replace",
            target_block_id="intro",
            blocks="[]",
            author_id="docs-foundation",
        )
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                connection.execute(
                    sa.insert(DocPage), [{"id": page}, {"id": other_page}]
                )
                for owner, snapshot in (
                    (page, revision),
                    (page, result),
                    (other_page, new_result),
                ):
                    connection.execute(_revision(owner, snapshot))
                connection.execute(proposal.values(id=pending))
                connection.execute(
                    proposal.values(status="accepted", accepted_revision_id=result)
                )
                connection.execute(
                    proposal.values(status="rejected", decision_note="Out of scope")
                )
                connection.execute(
                    proposal.values(
                        page_id=None,
                        base_revision_id=None,
                        kind="new_page",
                        target_block_id=None,
                        title="New guide",
                        slug="new-guide",
                        status="accepted",
                        accepted_revision_id=new_result,
                    )
                )
            values = {
                "status": status,
                "accepted_revision_id": result if has_result else None,
                "decision_note": decision_note,
            }
            statement = (
                proposal.values(**values)
                if write == "insert"
                else sa.update(DocProposal)
                .where(DocProposal.id == pending)
                .values(**values)
            )
            with (
                pytest.raises(sa.exc.IntegrityError, match=constraint),
                engine.begin() as connection,
            ):
                connection.execute(statement)
        finally:
            engine.dispose()


async def test_publication_pointer_allows_publish_autoflush(isolated_engine) -> None:
    """Allow the pointer to flush before its publication in the same transaction."""
    page_id, revision_id = uuid4(), uuid4()
    async with isolated_engine.begin() as connection:
        await connection.execute(
            sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
        )
        await connection.execute(sa.insert(DocPage).values(id=page_id))
        await connection.execute(_revision(page_id, revision_id))
    async with AsyncSession(isolated_engine) as session:
        page = await session.get(DocPage, page_id)
        assert page is not None
        page.published_revision_id = revision_id
        assert await session.get(DocPublication, revision_id) is None
        assert not session.is_modified(page)
        session.add(
            DocPublication(revision_id=revision_id, created_by="docs-foundation")
        )
        await session.commit()


@pytest.mark.parametrize(
    "old_public,new_public",
    [(False, False), (False, True), (True, True), (True, False)],
)
async def test_proposal_visibility_updates_notify_both_audiences(
    database_url: str,
    old_public: bool,
    new_public: bool,
) -> None:
    """A proposal update wakes every audience that could have observed either row."""
    with temporary_migrated_database(
        database_url, purpose="docs-proposal-notify"
    ) as url:
        engine = create_async_engine(url)
        proposal_id = uuid4()
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                await connection.execute(
                    sa.insert(DocProposal).values(
                        id=proposal_id,
                        kind="new_page",
                        title="New guide",
                        slug="new-guide",
                        blocks="[]",
                        public=old_public,
                        author_id="docs-foundation",
                    )
                )
            async with _heard(engine) as heard:
                async with engine.begin() as connection:
                    await connection.execute(
                        sa.update(DocProposal)
                        .where(DocProposal.id == proposal_id)
                        .values(public=new_public)
                    )
                expected = (
                    {"docs_drafts", "docs"}
                    if old_public or new_public
                    else {"docs_drafts"}
                )
                assert {
                    await asyncio.wait_for(heard.get(), 1) for _ in expected
                } == expected
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(heard.get(), 0.1)
        finally:
            await engine.dispose()


@pytest.mark.parametrize(
    "kind,public",
    [
        ("comment", False),
        ("comment", True),
        ("proposal", False),
        ("proposal", True),
        ("page", False),
    ],
)
async def test_doc_deletes_notify_committed_audiences(
    database_url: str, kind: str, public: bool
) -> None:
    """Supported deletes wake their former audiences only after commit."""
    with temporary_migrated_database(database_url, purpose="docs-delete-notify") as url:
        engine = create_async_engine(url)
        page, revision, draft, empty_page, comment, proposal = (
            uuid4() for _ in range(6)
        )
        tables: dict[str, type[DocPage] | type[DocComment] | type[DocProposal]] = {
            "page": DocPage,
            "comment": DocComment,
            "proposal": DocProposal,
        }
        table = tables[kind]
        deleted_id = {"page": empty_page, "comment": comment, "proposal": proposal}[
            kind
        ]
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.insert(User).values(user_id="docs-foundation", role=Role.ADMIN)
                )
                await connection.execute(
                    sa.insert(DocPage), [{"id": page}, {"id": empty_page}]
                )
                await connection.execute(_revision(page, revision))
                await connection.execute(_revision(page, draft))
                comment_statement = sa.text(
                    "INSERT INTO doc_comments (id, page_id, revision_id, body, "
                    "resolved, author_id, public) VALUES "
                    "(:id, :page, :revision, 'Retained thread', false, "
                    "'docs-foundation', :public)"
                )
                comment_values = {
                    "id": comment,
                    "page": page,
                    "revision": revision,
                    "public": public,
                }
                if not public:
                    await connection.execute(comment_statement, comment_values)
                await connection.execute(
                    sa.insert(DocPublication).values(
                        revision_id=revision, created_by="docs-foundation"
                    )
                )
                await connection.execute(
                    sa.update(DocPage)
                    .where(DocPage.id == page)
                    .values(revision_id=draft, published_revision_id=revision)
                )
                if public:
                    await connection.execute(comment_statement, comment_values)
                await connection.execute(
                    sa.insert(DocProposal).values(
                        id=proposal,
                        page_id=page,
                        base_revision_id=revision,
                        kind="replace",
                        target_block_id="intro",
                        blocks="[]",
                        public=public,
                        author_id="docs-foundation",
                    )
                )
            if kind == "page":
                with pytest.raises(sa.exc.IntegrityError, match="fk_doc_revisions"):
                    async with engine.begin() as connection:
                        await connection.execute(
                            sa.delete(DocPage).where(DocPage.id == page)
                        )
            records = {
                "users": "user_id",
                "doc_pages": "id",
                "doc_revisions": "id",
                "doc_publications": "revision_id",
                "doc_comments": "id",
                "doc_proposals": "id",
            }
            statement = sa.delete(table).where(table.id == deleted_id)
            existing = sa.select(table.id).where(table.id == deleted_id)
            expected = {"docs_drafts", "docs"} if public else {"docs_drafts"}
            async with _heard(engine) as heard:
                if kind == "comment":
                    for write, values in (
                        (
                            comment_statement,
                            comment_values
                            | {
                                "id": uuid4(),
                                "revision": revision if public else draft,
                            },
                        ),
                        (
                            sa.update(DocComment)
                            .where(DocComment.id == comment)
                            .values(body="Updated thread"),
                            {},
                        ),
                    ):
                        async with engine.begin() as connection:
                            await connection.execute(write, values)
                        assert {
                            await asyncio.wait_for(heard.get(), 1) for _ in expected
                        } == expected
                        with pytest.raises(TimeoutError):
                            await asyncio.wait_for(heard.get(), 0.1)
                async with engine.connect() as connection:
                    retained = {
                        name: (
                            await connection.execute(
                                sa.text(f"SELECT * FROM {name} ORDER BY {key}")
                            )
                        ).all()
                        for name, key in records.items()
                    }
                async with engine.connect() as connection:
                    transaction = await connection.begin()
                    await connection.execute(statement)
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(heard.get(), 0.1)
                    await transaction.rollback()
                    assert await connection.scalar(existing) == deleted_id
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(heard.get(), 0.1)
                async with engine.connect() as connection:
                    transaction = await connection.begin()
                    await connection.execute(statement)
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(heard.get(), 0.1)
                    await transaction.commit()
                    assert await connection.scalar(existing) is None
                    retained[table.__tablename__] = [
                        row
                        for row in retained[table.__tablename__]
                        if row._mapping["id"] != deleted_id
                    ]
                    for name, key in records.items():
                        assert (
                            await connection.execute(
                                sa.text(f"SELECT * FROM {name} ORDER BY {key}")
                            )
                        ).all() == retained[name]
                assert {
                    await asyncio.wait_for(heard.get(), 1) for _ in expected
                } == expected
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(heard.get(), 0.1)
        finally:
            await engine.dispose()
