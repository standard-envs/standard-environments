"""Documentation suggestions remain admissible beyond former author caps."""

from unittest.mock import AsyncMock, Mock

import pytest

from ge_api.services.docs_content import ProposalIn
from ge_api.services.docs_proposals import add_proposal
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("pending,recent", [(20, 0), (0, 10)])
@pytest.mark.asyncio
async def test_proposal_is_saved_after_former_author_limits(pending, recent):
    """A backlog or a day's submissions cannot refuse the next suggestion."""

    async def scalar(statement):
        """Answer the legacy count queries and report an available page slug."""
        sql = str(statement)
        if "count(" in sql:
            return pending if "doc_proposals.status" in sql else recent
        return None

    session = Mock(
        scalar=AsyncMock(side_effect=scalar), execute=AsyncMock(), commit=AsyncMock()
    )
    author = Principal(user_id="author", role=Role.CONTRIBUTOR, display_name="Author")
    body = ProposalIn(
        kind="new_page",
        title="A guide",
        slug="a-guide",
        blocks=[
            {
                "id": "intro",
                "type": "paragraph",
                "props": {},
                "content": [],
                "children": [],
            }
        ],
    )

    result = await add_proposal(session, author, body)

    assert result["title"] == "A guide"
    assert result["author_id"] == "author"
    assert session.add.call_args.args[0].slug == "a-guide"
    session.commit.assert_awaited_once()
