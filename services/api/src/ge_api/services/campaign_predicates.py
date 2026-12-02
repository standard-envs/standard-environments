"""SQL predicates shared by campaign reads and the cell recount."""

from typing import Any

import sqlalchemy as sa

from ge_api.db.tables import CampaignTask, RunGroup
from ge_api.services.visibility import carried_tile


def someone_else_in(campaign_id: Any, started_by: Any) -> sa.ColumnElement[bool]:
    """A group or claim by anyone but the starter; a converted round's carried tile is
    nobody's join, so the board and the recount share this one rule."""
    return sa.or_(
        sa.exists().where(
            RunGroup.campaign_id == campaign_id,
            RunGroup.submitted_by != started_by,
        ),
        sa.exists().where(
            CampaignTask.campaign_id == campaign_id,
            CampaignTask.contributor_user_id.is_not(None),
            CampaignTask.contributor_user_id != started_by,
            ~carried_tile(),
        ),
    )
