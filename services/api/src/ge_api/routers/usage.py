"""Page views: one log line per page a signed-in user opens, read by the Log Analytics
usage charts; nothing is written to the database."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, status

from ge_api.deps import CurrentUser
from ge_api.schemas import PageViewWrite

#: A child of uvicorn's error logger, so the line prints at INFO like `api_request`.
logger = logging.getLogger("uvicorn.error.ge_api.usage")

router = APIRouter(prefix="/usage", tags=["usage"])


@router.post("/page-views", status_code=status.HTTP_204_NO_CONTENT)
async def record_page_view(principal: CurrentUser, body: PageViewWrite) -> None:
    """Log the page path and the viewer's user id as one `page_view` line."""
    logger.info(
        "page_view %s", json.dumps({"path": body.path, "user": principal.user_id})
    )
