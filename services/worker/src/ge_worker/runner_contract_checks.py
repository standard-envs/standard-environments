"""Store runner readiness only for the current policy and probe."""

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunnerContractCheck, RunnerPreparationPolicy


async def claim_check(
    session: AsyncSession,
    deployment: str,
    environment: str,
    workflow_id: str,
    reference: str,
) -> UUID | None:
    """Claim the latest probe for this worker's selected policy."""
    policy, check = RunnerPreparationPolicy, RunnerContractCheck
    # Skip a policy being removed before the claim takes its foreign key lock.
    selected = (
        await session.execute(
            sa.select(policy.preparation_identity, policy.updated_at)
            .where(
                policy.deployment == deployment,
                policy.environment == environment,
                policy.request_workflow_id == workflow_id,
                policy.configured_reference == reference,
            )
            .with_for_update(key_share=True, read=True, skip_locked=True)
        )
    ).one_or_none()
    if selected is None:
        return None
    identity, updated_at = selected
    probe_id = uuid4()
    same_policy = sa.and_(
        check.preparation_identity == identity, check.policy_updated_at == updated_at
    )
    return await session.scalar(
        insert(check)
        .values(
            deployment=deployment,
            environment=environment,
            preparation_identity=identity,
            policy_updated_at=updated_at,
            probe_id=probe_id,
        )
        .on_conflict_do_update(
            index_elements=[check.deployment, check.environment],
            set_={
                "preparation_identity": identity,
                "policy_updated_at": updated_at,
                "probe_id": probe_id,
                "checked_at": sa.case((same_policy, check.checked_at)),
                "digest": sa.case((same_policy, check.digest)),
                "reason": sa.case((same_policy, check.reason)),
            },
            where=check.policy_updated_at <= updated_at,
        )
        .returning(check.probe_id)
    )


async def finish_check(
    session: AsyncSession,
    deployment: str,
    environment: str,
    probe_id: UUID,
    *,
    digest: str | None,
    reason: str | None,
) -> datetime | None:
    """Record the verdict if its claim and policy generation still own the row."""
    policy, check = RunnerPreparationPolicy, RunnerContractCheck
    return await session.scalar(
        sa.update(check)
        .where(
            check.deployment == deployment,
            check.environment == environment,
            check.probe_id == probe_id,
            sa.exists().where(
                policy.deployment == check.deployment,
                policy.environment == check.environment,
                policy.preparation_identity == check.preparation_identity,
                policy.updated_at == check.policy_updated_at,
            ),
        )
        .values(digest=digest, reason=reason, checked_at=sa.func.clock_timestamp())
        .returning(check.checked_at)
    )
