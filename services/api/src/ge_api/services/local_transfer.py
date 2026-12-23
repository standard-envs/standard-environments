"""Attribute local uploads and downloads to the caller's organization."""

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import Enum
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services.launch_admission import admit_launch
from ge_api.services.transfer_metering import TransferMeta, record_transfer_event
from ge_core.metering.transfer import TransferKind
from ge_core.ports.meter import SpendRefused

logger = logging.getLogger(__name__)

PAYMENT_REQUIRED: dict[str, Any] = {
    "description": "The caller's prepaid organization has no available credit"
}
_DOWNLOAD_REFUSAL = (
    "The organization paying for this download has no prepaid credit left. "
    "Ask an owner to add credit in Settings → Charges, then retry."
)


class LocalTransfer(Enum):
    """Feature and subject pairs written by the local transfer routes."""

    TASK_PULL = ("task_pull", "task")
    HARNESS_PULL = ("harness_pull", "harness_version")
    MCP_PULL = ("mcp_pull", "mcp_server")
    WORKFLOW_DOWNLOAD = ("artifact_download", "upload_session")
    TRIAL_DOWNLOAD = ("artifact_download", "trial")
    CONVERSATION_DOWNLOAD = ("artifact_download", "attempt")
    TASK_PUSH = ("task_push", "task")
    HARNESS_PUSH = ("task_push", "harness_version")
    SKILL_OVERLAY_PUSH = ("task_push", "upload_session")
    TRACE_PUSH = ("trace_push", "upload_session")


class _Unset:
    """Mark an upload whose caller has yet to look up its organization."""


_UNSET = _Unset()


async def paid_download(
    session: AsyncSession,
    user_id: str,
    transfer: LocalTransfer,
    subject_id: str | UUID,
) -> TransferMeta:
    """Check the caller's credit and keep that same payer for the response."""
    # Review note: ADR-0046 and STA-741 decision 3 use point-read admission.
    # Admitted downloads can finish after the balance falls below zero.
    try:
        organization_id = await admit_launch(session, user_id=user_id)
    except SpendRefused as exc:
        raise HTTPException(402, _DOWNLOAD_REFUSAL) from exc
    feature, subject_kind = transfer.value
    return TransferMeta(
        user_id=user_id,
        organization_id=str(organization_id) if organization_id is not None else None,
        feature=feature,
        subject_kind=subject_kind,
        subject_id=str(subject_id),
    )


@dataclass(slots=True)
class UploadBytes:
    """Count the payload as the existing upload parser consumes it."""

    received: int = 0

    async def count(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """Yield the original chunks and count their exact lengths."""
        async for chunk in chunks:
            self.received += len(chunk)
            yield chunk


async def record_upload(
    session: AsyncSession,
    user_id: str,
    transfer: LocalTransfer,
    subject_id: str | UUID,
    n_bytes: int,
    *,
    upload_id: UUID | None = None,
    organization_id: UUID | None | _Unset = _UNSET,
) -> bool:
    """Record accepted ingress at zero cost in the upload transaction; False when
    there was nothing to record or the database failed, which is logged, not raised."""
    if not n_bytes:
        return False
    feature, subject_kind = transfer.value
    await session.flush()
    try:
        async with session.begin_nested():
            if isinstance(organization_id, _Unset):
                organization_id = await session.scalar(
                    sa.select(sa.func.launch_organization(user_id))
                )
            await record_transfer_event(
                session,
                TransferMeta(
                    user_id=user_id,
                    organization_id=(
                        str(organization_id) if organization_id is not None else None
                    ),
                    feature=feature,
                    subject_kind=subject_kind,
                    subject_id=str(subject_id),
                    transfer_kind=TransferKind.INGRESS,
                    direction="ingress",
                    event_key=f"upload:{upload_id}" if upload_id is not None else None,
                ),
                n_bytes,
            )
    except SQLAlchemyError:
        logger.warning(
            "Transfer metering failed for %s %s", feature, subject_id, exc_info=True
        )
        return False
    return True
