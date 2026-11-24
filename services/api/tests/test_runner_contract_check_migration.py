"""Runner contract verdict migration and rollback on PostgreSQL."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from test_migrations import _alembic_config

from ge_api.db.tables import RunnerContractCheck, RunnerPreparationPolicy
from ge_api.testing import temporary_migrated_database
from ge_core.runner_images import RunnerImageRequest
from ge_worker.runner_policy import preparation_identity

PARENT = "e4a82b6c1d70"
REVISION = "acc7f3817f7a"
CHECK_NAME = "ck_runner_contract_checks_verdict_matches_completion"


def test_runner_contract_check_requires_one_completed_verdict(
    database_url: str,
) -> None:
    """Validate legal states and preserve a conflicting row on failed upgrade."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40, "c" * 64
    )
    reference = f"{request.repository}:main"
    digest = f"{request.repository}@sha256:{'d' * 64}"
    reason = "runner image does not match the selected contract"
    policy = {
        "deployment": "migration-test",
        "environment": request.provider,
        "preparation_identity": preparation_identity(request.workflow_id, reference),
    }
    now = datetime.now(UTC)
    check = RunnerContractCheck
    row = (check.deployment == policy["deployment"]) & (
        check.environment == policy["environment"]
    )
    update = sa.update(check).where(row)
    contradictory = update.values(checked_at=now, digest=digest, reason=reason)
    with temporary_migrated_database(database_url, purpose="runner-verdict") as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        try:
            command.downgrade(config, PARENT)
            with engine.begin() as connection:
                connection.execute(
                    sa.insert(RunnerPreparationPolicy).values(
                        **policy,
                        request_workflow_id=request.workflow_id,
                        configured_reference=reference,
                        updated_at=now,
                    )
                )
                connection.execute(
                    sa.insert(check).values(
                        **policy,
                        policy_updated_at=now,
                        probe_id=uuid4(),
                        checked_at=now,
                        digest=digest,
                        reason=reason,
                    )
                )

            with pytest.raises(sa.exc.IntegrityError, match=CHECK_NAME):
                command.upgrade(config, REVISION)
            with engine.begin() as connection:
                assert (
                    connection.scalar(
                        sa.text("SELECT version_num FROM alembic_version")
                    )
                    == PARENT
                )
                assert connection.execute(
                    sa.select(check.digest, check.reason).where(row)
                ).one() == (digest, reason)
                connection.execute(update.values(reason=None))

            command.upgrade(config, REVISION)
            with engine.begin() as connection:
                for checked_at, value, refusal in (
                    (None, None, None),
                    (now, digest, None),
                    (now, None, reason),
                ):
                    connection.execute(
                        update.values(
                            checked_at=checked_at, digest=value, reason=refusal
                        )
                    )
            with (
                pytest.raises(sa.exc.IntegrityError, match=CHECK_NAME),
                engine.begin() as connection,
            ):
                connection.execute(contradictory)

            command.downgrade(config, PARENT)
            with engine.begin() as connection:
                connection.execute(contradictory)
            with (
                pytest.raises(sa.exc.IntegrityError, match=CHECK_NAME),
                engine.begin() as connection,
            ):
                connection.execute(
                    update.values(checked_at=None, digest=digest, reason=None)
                )
        finally:
            engine.dispose()
