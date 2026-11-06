"""Documentation suggestion admission and decision contracts."""

import asyncio
import io
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_docs_pages import ADMIN, READER, block, create, edit, image_block, publish
from test_docs_pages import authenticated_requests_only as authenticated_requests_only

from ge_api.db.tables import User
from ge_api.db.tables.docs import DocPage, DocProposal, DocRevision
from ge_api.services import docs_pages as pages
from ge_api.services import docs_proposals as docs
from ge_api.services.docs_content import (
    AcceptIn,
    PageEdit,
    PageIn,
    ProposalIn,
    RejectIn,
)
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(
    "text",
    ["a" * 240_000, '\\\n"\t' * 20_000, "🙂" * 50_000],
    ids=["ascii", "escaped", "unicode"],
)
async def test_proposal_pages_bound_serialized_content(client, users, session, text):
    """Large historical suggestions remain reachable through smaller byte pages."""
    session.add_all(
        [
            DocProposal(
                kind="new_page",
                title=f"Guide {index}",
                slug=f"guide-{index}",
                blocks=json.dumps([block(text)]),
                position=0,
                status="rejected",
                decision_note="Reviewed",
                public=True,
                author_id="dev-contributor",
                decided_by="dev-admin",
                decided_by_name="Dev Admin",
                decided_at=datetime.now(UTC),
                created_at=datetime.now(UTC) - timedelta(days=index // 10 + 1),
            )
            for index in range(100)
        ]
    )
    await session.commit()
    response = await client.get("/docs/proposals?limit=100", headers=READER)
    assert response.status_code == 200, response.text
    assert len(response.content) <= 2 * 1024 * 1024
    first = response.json()
    assert first["total"] == 100 and 0 < len(first["items"]) < 100
    following = await client.get(
        f"/docs/proposals?limit=100&offset={len(first['items'])}", headers=READER
    )
    assert following.status_code == 200, following.text
    assert first["items"][-1]["id"] != following.json()["items"][0]["id"]
    assert all(
        item["blocks"][0]["content"][0]["text"] == text for item in first["items"]
    )


async def test_new_page_proposals_reject_current_private_draft_slugs(client, users):
    """Operators can check their private draft slugs before first publication."""
    await create(client, slug="already-owned")
    response = await client.post(
        "/docs/proposals",
        headers=ADMIN,
        json={
            "kind": "new_page",
            "title": "Suggestion",
            "slug": "already-owned",
            "blocks": [block()],
        },
    )
    assert response.status_code == 409, response.text
    assert (await client.get("/docs/proposals", headers=ADMIN)).json()["total"] == 0


async def test_private_slug_admission_does_not_expose_draft_existence(client, users):
    """Public validation cannot reveal private slug ownership before an image error."""
    await create(client, slug="private-owned", title="Hidden draft title")
    for slug in ("private-owned", "unused-slug"):
        response = await client.post(
            "/docs/proposals",
            headers=READER,
            json={
                "kind": "new_page",
                "title": "Suggestion",
                "slug": slug,
                "blocks": [image_block("f" * 64)],
            },
        )
        assert response.status_code == 422, response.text
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "title": "Suggestion",
            "slug": "private-owned",
            "blocks": [block()],
        },
    )
    assert response.status_code == 200, response.text
    assert "Hidden draft title" not in response.text
    decision = await client.post(
        f"/docs/proposals/{response.json()['id']}/accept",
        headers=ADMIN,
        json={},
    )
    assert decision.status_code == 409, decision.text
    assert (
        await client.get("/docs/pages/private-owned?view=draft", headers=ADMIN)
    ).json()["title"] == "Hidden draft title"


async def test_operator_proposals_on_unpublished_pages_remain_private(
    client, users, session
):
    """A new suggestion on an unpublished page stays private despite its history."""
    page = await create(client)
    await publish(client, page)
    await session.execute(
        sa.update(DocPage)
        .where(DocPage.id == UUID(page["id"]))
        .values(published_revision_id=None)
    )
    await session.commit()
    response = await client.post(
        "/docs/proposals",
        headers=ADMIN,
        json={
            "kind": "insert",
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "target_block_id": "intro",
            "blocks": [block("Private suggestion", "suggested")],
        },
    )
    assert response.status_code == 200, response.text
    public = (await client.get("/docs/proposals", headers=READER)).json()
    assert public["total"] == 0 and not public["items"]
    private = (await client.get("/docs/proposals", headers=ADMIN)).json()
    assert private["total"] == 1
    assert (
        private["items"][0]["blocks"][0]["content"][0]["text"] == "Private suggestion"
    )


async def test_proposals_accept_once_into_draft_and_preserve_help_targets(
    client, users
):
    """Acceptance preserves the original contextual anchor and never publishes
    content."""
    page = await create(client)
    await publish(client, page)
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "replace",
            "target_block_id": "intro",
            "blocks": [block("Suggested instructions", "new-id")],
        },
    )
    assert response.status_code == 200, response.text
    proposal = response.json()
    assert (await client.get("/docs/proposals", headers=as_user("dev-lab"))).json()[
        "total"
    ] == 1
    accepted = await client.post(
        f"/docs/proposals/{proposal['id']}/accept",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["blocks"][0]["id"] == "intro"
    assert accepted.json()["targets"][0]["block_id"] == "intro"
    assert accepted.json()["published_revision_id"] == page["revision_id"]
    assert (
        await client.post(
            f"/docs/proposals/{proposal['id']}/accept",
            headers=ADMIN,
            json={"expected_revision_id": accepted.json()["revision_id"]},
        )
    ).status_code == 409
    assert (await client.get("/docs/pages/guide", headers=READER)).json()["blocks"][0][
        "content"
    ][0]["text"] == "Original instructions"
    assert (await client.get("/docs/proposals", headers=READER)).json()["items"][0][
        "accepted_revision_id"
    ] is None


async def test_stale_insertion_proposals_do_not_overwrite(client, users):
    """A valid insertion needs review again after its immutable base becomes stale."""
    page = await create(client)
    await publish(client, page)
    body = {
        "page_id": page["id"],
        "base_revision_id": page["revision_id"],
        "kind": "insert",
        "target_block_id": "intro",
        "blocks": [block("Inserted", "fresh-id")],
    }
    response = await client.post("/docs/proposals", headers=READER, json=body)
    assert response.status_code == 200, response.text
    proposal = response.json()
    changed = await edit(client, page, title="Changed")
    assert (
        await client.post(
            f"/docs/proposals/{proposal['id']}/accept",
            headers=ADMIN,
            json={"expected_revision_id": changed["revision_id"]},
        )
    ).status_code == 409


async def test_new_page_proposal_is_private_after_acceptance(client, users):
    """Any vetted user can suggest a new page; acceptance creates only a private
    draft."""
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "title": "New guide",
            "slug": "new-guide",
            "blocks": [block()],
        },
    )
    assert response.status_code == 200, response.text
    proposal = response.json()
    accepted = await client.post(
        f"/docs/proposals/{proposal['id']}/accept", headers=ADMIN, json={}
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["published_revision_id"] is None
    assert (
        await client.get("/docs/pages/new-guide", headers=READER)
    ).status_code == 404


async def test_concurrent_edits_and_accepts_have_exactly_one_winner(isolated_engine):
    """Real committed concurrent requests cannot lose an edit or apply a proposal
    twice."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    principal = Principal(user_id="docs-race", role=Role.ADMIN)
    async with factory() as seed:
        seed.add(User(user_id=principal.user_id, role=Role.ADMIN))
        await seed.commit()
        page = await pages.create_page(
            seed, principal, PageIn(slug="races", title="Races", blocks=[block()])
        )

    async def save(title):
        """Race an independent request against the same expected draft revision."""
        async with factory() as writer:
            try:
                return await pages.edit_page(
                    writer,
                    principal,
                    page["id"],
                    PageEdit(
                        slug="races",
                        title=title,
                        blocks=[block()],
                        expected_revision_id=page["revision_id"],
                    ),
                )
            except HTTPException as exc:
                return exc.status_code

    edits = await asyncio.gather(save("First writer"), save("Second writer"))
    assert sum(isinstance(result, dict) for result in edits) == 1
    assert 409 in edits
    winner = next(result for result in edits if isinstance(result, dict))
    async with factory() as writer:
        proposal = await docs.add_proposal(
            writer,
            principal,
            ProposalIn(
                page_id=page["id"],
                base_revision_id=winner["revision_id"],
                kind="insert",
                target_block_id="intro",
                blocks=[block("Inserted", "new-block")],
            ),
        )

    async def accept():
        """Race two operator decisions against the same pending proposal."""
        async with factory() as writer:
            try:
                return await docs.accept_proposal(
                    writer,
                    principal,
                    proposal["id"],
                    AcceptIn(expected_revision_id=winner["revision_id"]),
                )
            except HTTPException as exc:
                return exc.status_code

    accepted = await asyncio.gather(accept(), accept())
    assert sum(isinstance(result, dict) for result in accepted) == 1
    assert 409 in accepted
    async with factory() as check:
        count = await check.scalar(
            sa.select(sa.func.count())
            .select_from(DocRevision)
            .where(DocRevision.page_id == page["id"])
        )
    assert count == 3


async def test_rejection_explanation_is_preserved_for_readers(client, users):
    """A rejected public suggestion retains its operator's bounded explanation."""
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={"kind": "new_page", "title": "Idea", "slug": "idea", "blocks": [block()]},
    )
    proposal = response.json()
    response = await client.post(
        f"/docs/proposals/{proposal['id']}/reject",
        headers=ADMIN,
        json={"reason": "Covered by the existing guide."},
    )
    assert response.status_code == 200, response.text
    assert response.json()["decision_note"] == "Covered by the existing guide."
    visible = (await client.get("/docs/proposals", headers=READER)).json()["items"][0]
    assert visible["decision_note"] == "Covered by the existing guide."


@pytest.mark.parametrize("operation", ["create", "edit", "proposal"])
async def test_creation_route_slug_is_reserved_at_every_admission(
    client, users, operation
):
    """The creation route cannot become a page slug through edits or suggestions."""
    body = {"slug": "new", "title": "A real title", "blocks": [block()]}
    if operation == "edit":
        page = await create(client)
        response = await client.put(
            f"/docs/pages/{page['id']}",
            headers=ADMIN,
            json=body | {"expected_revision_id": page["revision_id"]},
        )
    else:
        path = "/docs/proposals" if operation == "proposal" else "/docs/pages"
        response = await client.post(
            path,
            headers=READER if operation == "proposal" else ADMIN,
            json=body | ({"kind": "new_page"} if operation == "proposal" else {}),
        )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("title", ["   ", "\t\n"])
async def test_blank_new_page_proposal_titles_are_rejected_on_submission(
    client, users, title
):
    """Reject blank titles before a proposal can reach operator acceptance."""
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "slug": "valid-proposal",
            "title": title,
            "blocks": [block()],
        },
    )
    assert response.status_code == 422, response.text
    assert (await client.get("/docs/proposals", headers=READER)).json()["total"] == 0


@pytest.mark.parametrize(
    ("kind", "replacement"),
    [
        ("insert", [block("Duplicate target", "intro")]),
        (
            "replace",
            [block("New first block", "replacement"), block("Collision", "elsewhere")],
        ),
        (
            "replace",
            [block("Rewritten first ID", "replacement"), block("Collision", "intro")],
        ),
    ],
    ids=["insert-existing-target", "replace-existing-sibling", "rewritten-target"],
)
async def test_proposal_admission_rejects_conflicts_in_combined_base(
    client, users, kind, replacement
):
    """Reject transformed block conflicts before storing an invalid suggestion."""
    page = await create(client, blocks=[block(), block("Keep this", "elsewhere")])
    await publish(client, page)
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": kind,
            "target_block_id": "intro",
            "blocks": replacement,
        },
    )
    assert response.status_code == 422, response.text
    assert (await client.get("/docs/proposals", headers=READER)).json()["total"] == 0


@pytest.mark.parametrize("reuse_removed_child", [False, True])
async def test_proposal_admission_preserves_valid_replacement_ids(
    client, users, reuse_removed_child
):
    """Allow the target ID and IDs freed when the replaced subtree is removed."""
    original = block() | {"children": [block("Old nested section", "nested")]}
    page = await create(client, blocks=[original, block("Keep this", "elsewhere")])
    await publish(client, page)
    replacement = [block("Updated instructions", "intro")]
    if reuse_removed_child:
        replacement = [
            block("First ID is rewritten", "replacement"),
            block("Promoted nested section", "nested"),
        ]
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "replace",
            "target_block_id": "intro",
            "blocks": replacement,
        },
    )
    assert response.status_code == 200, response.text
    accepted = await client.post(
        f"/docs/proposals/{response.json()['id']}/accept",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert accepted.status_code == 200, accepted.text
    expected_ids = (
        ["intro", "nested", "elsewhere"]
        if reuse_removed_child
        else ["intro", "elsewhere"]
    )
    assert [item["id"] for item in accepted.json()["blocks"]] == expected_ids


@pytest.mark.parametrize("retain_targeted_child", [False, True])
async def test_proposal_admission_preserves_existing_child_targets(
    client, users, retain_targeted_child
):
    """A replacement must retain every block referenced by the base page's links."""
    child = block("Linked child section", "linked-child")
    page = await create(
        client,
        blocks=[block() | {"children": [child]}],
        targets=[
            {"key": "guide", "block_id": "intro"},
            {"key": "linked-section", "block_id": "linked-child"},
        ],
    )
    await publish(client, page)
    replacement = block("Proposed replacement", "replacement")
    if retain_targeted_child:
        replacement["children"] = [child]
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "replace",
            "target_block_id": "intro",
            "blocks": [replacement],
        },
    )
    if not retain_targeted_child:
        assert response.status_code == 422, response.text
        assert (await client.get("/docs/proposals", headers=READER)).json()[
            "total"
        ] == 0
        return
    assert response.status_code == 200, response.text
    accepted = await client.post(
        f"/docs/proposals/{response.json()['id']}/accept",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["targets"] == page["targets"]
    assert accepted.json()["blocks"][0]["children"][0]["id"] == "linked-child"


@pytest.mark.parametrize("kind", ["insert", "new_page"])
@pytest.mark.parametrize("uploaded", [False, True])
async def test_proposal_images_require_existing_metadata(client, users, kind, uploaded):
    """Image proposals need uploaded CAS metadata before they enter the review queue."""
    sha = "a" * 64
    if uploaded:
        content = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(content, "PNG")
        image = await client.post(
            "/docs/images",
            headers=ADMIN,
            files={"file": ("proposal.png", content.getvalue(), "image/png")},
        )
        assert image.status_code == 200, image.text
        sha = image.json()["sha256"]
        source = await create(
            client, slug="published-image-source", blocks=[block(), image_block(sha)]
        )
        await publish(client, source)
    body = {"kind": kind, "blocks": [image_block(sha)]}
    if kind == "insert":
        page = await create(client)
        await publish(client, page)
        body.update(
            page_id=page["id"],
            base_revision_id=page["revision_id"],
            target_block_id="intro",
        )
    else:
        body.update(title="Proposed illustrated guide", slug="illustrated-guide")
    response = await client.post("/docs/proposals", headers=READER, json=body)
    assert response.status_code == (200 if uploaded else 422), response.text
    queued = (await client.get("/docs/proposals", headers=READER)).json()
    assert queued["total"] == (1 if uploaded else 0)
    if uploaded:
        expected = (
            {"expected_revision_id": page["revision_id"]} if kind == "insert" else {}
        )
        accepted = await client.post(
            f"/docs/proposals/{response.json()['id']}/accept",
            headers=ADMIN,
            json=expected,
        )
        assert accepted.status_code == 200, accepted.text


async def test_decisions_record_operator_snapshot_once(isolated_engine):
    """Accepted and rejected decisions keep the deciding operator and timestamp."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    author = Principal(
        user_id="docs-author", role=Role.CONTRIBUTOR, display_name="Author"
    )
    reviewer = Principal(
        user_id="docs-reviewer", role=Role.ADMIN, display_name="Reviewer"
    )
    async with factory() as session:
        session.add_all(
            [
                User(user_id=author.user_id, role=author.role),
                User(user_id=reviewer.user_id, role=reviewer.role),
            ]
        )
        await session.commit()
        accepted = await docs.add_proposal(
            session,
            author,
            ProposalIn(
                kind="new_page", title="Accepted", slug="accepted", blocks=[block()]
            ),
        )
        rejected = await docs.add_proposal(
            session,
            author,
            ProposalIn(
                kind="new_page", title="Rejected", slug="rejected", blocks=[block()]
            ),
        )
        assert accepted["decided_by"] is None and accepted["decided_at"] is None
        result = await docs.accept_proposal(
            session, reviewer, accepted["id"], AcceptIn()
        )
        assert result["decided_by"] == reviewer.user_id
        assert result["decided_by_name"] == "Reviewer"
        assert result["decided_at"] is not None
        refusal = await docs.reject_proposal(
            session, reviewer, rejected["id"], RejectIn(reason="  Not needed  ")
        )
        assert refusal["decided_by"] == reviewer.user_id
        assert refusal["decided_by_name"] == "Reviewer"
        assert refusal["decided_at"] is not None
        assert refusal["decision_note"] == "Not needed"
        with pytest.raises(HTTPException) as repeated:
            await docs.reject_proposal(
                session, reviewer, rejected["id"], RejectIn(reason="Again")
            )
        assert repeated.value.status_code == 409
        listed = await docs.proposals(session, author, None, None, 100, 0)
        outcomes = {item["id"]: item for item in listed["items"]}
        for proposal in (accepted, rejected):
            assert outcomes[proposal["id"]]["decided_by"] == reviewer.user_id
            assert outcomes[proposal["id"]]["decided_by_name"] == "Reviewer"
            assert outcomes[proposal["id"]]["decided_at"] is not None


def test_decision_migration_preserves_unknown_history(database_url):
    """Old decisions remain unattributed through upgrade and rollback."""
    from alembic import command
    from test_migrations import _alembic_config

    from ge_api.testing import temporary_migrated_database

    with temporary_migrated_database(database_url, purpose="docs-decision") as url:
        config = _alembic_config(url)
        command.downgrade(config, "09c37f5a812d")
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO users (user_id, role) "
                        "VALUES ('historic-author', 'contributor')"
                    )
                )
                connection.execute(
                    sa.text(
                        "INSERT INTO doc_proposals (id, kind, blocks, position, "
                        "status, public, author_id, decision_note) VALUES "
                        "('5b4e6746-94a8-49d8-9986-6d8df7a442e3', 'new_page', '[]', "
                        "0, 'rejected', true, 'historic-author', 'Old decision')"
                    )
                )
            command.upgrade(config, "head")
            with engine.connect() as connection:
                row = connection.execute(
                    sa.text(
                        "SELECT decided_by, decided_by_name, decided_at "
                        "FROM doc_proposals"
                    )
                ).one()
                assert tuple(row) == (None, None, None)
            command.downgrade(config, "09c37f5a812d")
            with engine.connect() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT decision_note FROM doc_proposals")
                    )
                    == "Old decision"
                )
                assert "decided_by" not in {
                    column["name"]
                    for column in sa.inspect(connection).get_columns("doc_proposals")
                }
        finally:
            engine.dispose()


async def test_decision_permissions_and_reason_on_http_api(client, users):
    """Only operators decide and blank rejections leave proposals pending."""
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "title": "An idea",
            "slug": "an-idea",
            "blocks": [block()],
        },
    )
    assert response.status_code == 200
    proposal_id = response.json()["id"]
    denied = await client.post(
        f"/docs/proposals/{proposal_id}/reject", headers=READER, json={"reason": "No"}
    )
    assert denied.status_code == 403
    blank = await client.post(
        f"/docs/proposals/{proposal_id}/reject", headers=ADMIN, json={"reason": "   "}
    )
    assert blank.status_code == 422
    queued = (await client.get("/docs/proposals", headers=READER)).json()["items"][0]
    assert queued["status"] == "pending" and queued["decided_at"] is None
    decided = await client.post(
        f"/docs/proposals/{proposal_id}/reject",
        headers=ADMIN,
        json={"reason": "Already covered"},
    )
    assert decided.status_code == 200
    assert decided.json()["decided_by"] == "dev-admin"
    assert decided.json()["decided_at"] is not None
    visible = (await client.get("/docs/proposals", headers=READER)).json()["items"][0]
    assert (
        visible["decided_by"] == "dev-admin"
        and visible["decided_at"] == decided.json()["decided_at"]
    )


async def test_private_draft_proposals_are_visible_only_to_operators(client, users):
    """A proposal based on an unpublished draft never enters a reader's queue."""
    page = await create(client)
    await publish(client, page)
    draft = await edit(client, page, title="Unpublished")
    response = await client.post(
        "/docs/proposals",
        headers=ADMIN,
        json={
            "page_id": page["id"],
            "base_revision_id": draft["revision_id"],
            "kind": "replace",
            "target_block_id": "intro",
            "blocks": [block("Private suggestion", "other")],
        },
    )
    assert response.status_code == 200, response.text
    reader = await client.get("/docs/proposals", headers=READER)
    operator = await client.get("/docs/proposals", headers=ADMIN)
    assert reader.json()["total"] == 0 and reader.json()["items"] == []
    assert operator.json()["total"] == 1
    assert operator.json()["items"][0]["id"] == response.json()["id"]


async def test_insertion_acceptance_preserves_nested_target_order(client, users):
    """Accepted inserted blocks follow their target inside the same parent."""
    parent = block("Parent", "parent")
    parent["children"] = [
        block("Before", "before"),
        block("Target", "target"),
        block("After", "after"),
    ]
    page = await create(client, blocks=[block(), parent])
    await publish(client, page)
    submitted = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "insert",
            "target_block_id": "target",
            "blocks": [block("Inserted", "inserted")],
        },
    )
    assert submitted.status_code == 200, submitted.text
    accepted = await client.post(
        f"/docs/proposals/{submitted.json()['id']}/accept",
        headers=ADMIN,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert accepted.status_code == 200, accepted.text
    assert [child["id"] for child in accepted.json()["blocks"][1]["children"]] == [
        "before",
        "target",
        "inserted",
        "after",
    ]
    assert accepted.json()["published_revision_id"] == page["revision_id"]


async def test_contributor_cannot_accept_proposal(client, users):
    """A rejected contributor decision leaves the proposal and draft unchanged."""
    page = await create(client)
    await publish(client, page)
    submitted = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "page_id": page["id"],
            "base_revision_id": page["revision_id"],
            "kind": "insert",
            "target_block_id": "intro",
            "blocks": [block("Inserted", "inserted")],
        },
    )
    assert submitted.status_code == 200, submitted.text
    denied = await client.post(
        f"/docs/proposals/{submitted.json()['id']}/accept",
        headers=READER,
        json={"expected_revision_id": page["revision_id"]},
    )
    assert denied.status_code == 403
    result = await client.get("/docs/proposals", headers=ADMIN)
    assert result.json()["items"][0]["status"] == "pending"
    draft = await client.get("/docs/pages/guide?view=draft", headers=ADMIN)
    assert draft.json()["revision_id"] == page["revision_id"]


async def test_proposal_pending_limit_recovers_after_decision(client, users, session):
    """A contributor can submit again once an operator resolves a pending suggestion."""
    session.add_all(
        [
            DocProposal(
                kind="new_page",
                title=f"Idea {i}",
                slug=f"idea-{i}",
                blocks="[]",
                author_id="dev-contributor",
                status="pending",
                public=True,
                position=0,
                created_at=datetime.now(UTC) - timedelta(days=2),
            )
            for i in range(20)
        ]
    )
    await session.flush()
    body = {"kind": "new_page", "title": "Next", "slug": "next", "blocks": [block()]}
    blocked = await client.post("/docs/proposals", headers=READER, json=body)
    assert blocked.status_code == 429, blocked.text
    queue = await client.get("/docs/proposals?status=pending", headers=ADMIN)
    assert queue.json()["total"] == 20
    decision = await client.post(
        f"/docs/proposals/{queue.json()['items'][0]['id']}/reject",
        headers=ADMIN,
        json={"reason": "Reviewed"},
    )
    assert decision.status_code == 200, decision.text
    accepted = await client.post("/docs/proposals", headers=READER, json=body)
    assert accepted.status_code == 200, accepted.text
    assert (await client.get("/docs/proposals?status=rejected", headers=ADMIN)).json()[
        "total"
    ] == 1


async def test_proposal_daily_rate_limit_recovers_with_time(client, users, session):
    """The recent-write limit counts decisions and frees a slot after its window."""
    body = {"kind": "new_page", "title": "Idea", "slug": "idea", "blocks": [block()]}
    ids = []
    for _ in range(10):
        response = await client.post("/docs/proposals", headers=READER, json=body)
        assert response.status_code == 200, response.text
        ids.append(response.json()["id"])
    blocked = await client.post("/docs/proposals", headers=READER, json=body)
    assert blocked.status_code == 429, blocked.text
    other = await client.post("/docs/proposals", headers=as_user("dev-lab"), json=body)
    assert other.status_code == 200, other.text
    await session.execute(
        sa.update(DocProposal)
        .where(DocProposal.id == UUID(ids[0]))
        .values(created_at=datetime.now(UTC) - timedelta(days=2))
    )
    await session.flush()
    allowed = await client.post("/docs/proposals", headers=READER, json=body)
    assert allowed.status_code == 200, allowed.text


async def test_concurrent_proposals_cannot_exceed_daily_limit(isolated_engine):
    """Independent transactions cannot both take the last daily submission slot."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    principal = Principal(user_id="proposal-rate-race", role=Role.CONTRIBUTOR)
    async with factory() as seed:
        seed.add(User(user_id=principal.user_id, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add_all(
            [
                DocProposal(
                    kind="new_page",
                    title=f"Idea {i}",
                    slug=f"idea-{i}",
                    blocks="[]",
                    author_id=principal.user_id,
                    status="rejected",
                    decision_note="Reviewed",
                    public=True,
                    position=0,
                )
                for i in range(9)
            ]
        )
        await seed.commit()

    async def submit():
        """Attempt one submission using an independent database transaction."""
        async with factory() as writer:
            try:
                return await docs.add_proposal(
                    writer,
                    principal,
                    ProposalIn(
                        kind="new_page", title="Race", slug="race", blocks=[block()]
                    ),
                )
            except HTTPException as exc:
                return exc.status_code

    results = await asyncio.gather(submit(), submit())
    assert sum(isinstance(result, dict) for result in results) == 1
    assert 429 in results


async def test_new_page_suggestions_reject_published_slug_aliases(client, users):
    """A published slug stays reserved after a page is renamed."""
    page = await create(client, slug="old-guide")
    await publish(client, page)
    renamed = await edit(client, page, slug="new-guide")
    await publish(client, renamed)
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "title": "Other",
            "slug": "old-guide",
            "blocks": [block()],
        },
    )
    assert response.status_code == 409, response.text
    assert (await client.get("/docs/proposals", headers=READER)).json()["total"] == 0
    response = await client.post(
        "/docs/proposals",
        headers=READER,
        json={
            "kind": "new_page",
            "title": "Other",
            "slug": "available",
            "blocks": [block()],
        },
    )
    assert response.status_code == 200, response.text


async def test_public_proposal_images_require_published_reference(
    client, users, session
):
    """Keep unpublished uploads private when a public proposal guesses their hash."""
    content = io.BytesIO()
    Image.new("RGB", (2, 2), "purple").save(content, "PNG")
    upload = await client.post(
        "/docs/images",
        headers=ADMIN,
        files={"file": ("private.png", content.getvalue(), "image/png")},
    )
    assert upload.status_code == 200, upload.text
    sha = upload.json()["sha256"]
    idea = {
        "kind": "new_page",
        "title": "Idea",
        "slug": "image-idea",
        "blocks": [image_block(sha)],
    }
    for headers in (READER, ADMIN):
        denied = await client.post("/docs/proposals", headers=headers, json=idea)
        assert denied.status_code == 422, denied.text
    assert (await client.get(f"/docs/images/{sha}", headers=READER)).status_code == 404
    draft = await create(client, slug="image-source")
    private = await client.post(
        "/docs/proposals",
        headers=ADMIN,
        json={
            "kind": "insert",
            "page_id": draft["id"],
            "base_revision_id": draft["revision_id"],
            "target_block_id": "intro",
            "blocks": [image_block(sha)],
        },
    )
    assert private.status_code == 200, private.text
    assert (await client.get("/docs/proposals", headers=READER)).json()["total"] == 0
    with_image = await edit(client, draft, blocks=[block(), image_block(sha)])
    await publish(client, with_image)
    public = await client.post("/docs/proposals", headers=READER, json=idea)
    assert public.status_code == 200, public.text
    assert (await client.get(f"/docs/images/{sha}", headers=READER)).status_code == 200
    await session.execute(
        sa.update(DocPage)
        .where(DocPage.id == UUID(draft["id"]))
        .values(published_revision_id=None)
    )
    await session.flush()
    assert (await client.get(f"/docs/images/{sha}", headers=READER)).status_code == 404
