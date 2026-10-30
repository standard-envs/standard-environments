"""Document-read admission shares retained-review backend ownership and budgets."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.human_reviews import HumanReviewReadReservation
from ge_api.services import human_review_admission as admission
from ge_api.services.human_review_admission import (
    complete_owned_work as complete_owned_work,
)


@asynccontextmanager
async def read_reservation(
    session: AsyncSession, principal_id: str
) -> AsyncIterator[bool]:
    """Reserve each logical document read until its complete storage work has ended."""
    async with admission.review_reservation(
        session,
        principal_id,
        HumanReviewReadReservation,
        {},
        max_active=admission.MAX_ACTIVE_PREPARATIONS,
        max_principal=admission.MAX_PRINCIPAL_PREPARATIONS,
    ) as admitted:
        yield admitted
