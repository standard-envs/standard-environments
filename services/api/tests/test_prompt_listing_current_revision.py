"""Draft revision metadata accepts complete listing selections."""

from uuid import UUID, uuid4

from prompt_workspace_helpers import _linked, _listing, _put
from test_repo_imports_api import repo as repo  # noqa: F401

from ge_api.services.prompt_task_listing import _draft_revisions


async def test_draft_metadata_query_accepts_more_than_asyncpg_argument_limit(
    client, session, users, repo
):
    """The actual PostgreSQL query accepts a full UUID selection and filters misses."""
    benchmark, _ = await _linked(client, repo)
    listing = (await _listing(client, benchmark)).json()
    saved = await _put(client, benchmark, listing["tasks"][0]["path"], b"New root.\n")
    assert saved.status_code == 200, saved.text
    draft_id, revision_id = (
        UUID(saved.json()[key]) for key in ("draft_id", "revision_id")
    )
    selected = [uuid4() for _ in range(32_767)] + [draft_id]
    revisions = await _draft_revisions(session, selected)
    assert set(revisions) == {draft_id}
    assert revisions[draft_id][0] == revision_id
    assert await _draft_revisions(session, []) == {}
