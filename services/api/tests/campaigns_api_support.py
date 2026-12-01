"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from uuid import UUID, uuid4

import sqlalchemy as sa
import test_z_harbor_dataset_concurrency as concurrency
from run_groups_api_support import USER, _versioned_codex_launch

from ge_api.db.tables import (
    Campaign,
    UserCredential,
)

race_database = concurrency.race_database
ADMIN = "dev-admin"
CAMPAIGN_LAUNCH_WRITE_PREFIXES = tuple(
    f"{operation} {table} "
    for operation in ("insert into", "update", "delete from")
    for table in (
        "campaign_tasks",
        "run_groups",
        "run_group_jobs",
        "job_submissions",
    )
)
#: A named judge other than the task default a plain launch keeps.
OWN_JUDGE = {
    "REWARDKIT_JUDGE": "claude-code",
    "REWARDKIT_MODEL": "claude-haiku-4-5-20251001",
}
#: The env a job judged by `OWN_JUDGE` stores; a judge naming no level runs at medium.
OWN_JUDGE_ENV = {**OWN_JUDGE, "CLAUDE_CODE_MODEL_EFFORT": "medium"}
_DRAFT = {"draft_id": str(uuid4()), "expected_revision_id": str(uuid4())}
SETUP_FIELDS = {
    "harness",
    "harness_version",
    "provider",
    "model",
    "reasoning_effort",
    "options",
    "n_attempts",
    "judge",
    "lane",
}
# Each launch field is decided here, so a new one cannot skip the lock unnoticed.
LOCKED_LAUNCH_FIELDS = {
    "agents",
    "models",
    "targets",
    "agent_options",
    "model_effort",
    "keeps_default_effort",
    "n_attempts",
    "sandbox",
    "harness_versions",
    "env",
}
REFUSED_LAUNCH_FIELDS = {"skill_overlay_id", "use_active_skill", "task_drafts"}
# A contributor's own credential, route and spend; `compaction` lands only on a
# self-hosted route, which a campaign refuses.
OWN_LAUNCH_FIELDS = {
    "automatic_retry",
    "compaction",
    "credential_id",
    "estimated_usd",
    "gateway",
    "judge_credential_id",
    "max_concurrency",
}


async def _campaign_row(session, started: dict) -> Campaign:
    """The stored campaign, read fresh."""
    session.expire_all()
    return await session.get(Campaign, UUID(started["campaign_id"]))


async def _bench(client, session, fake_catalogs, *, count: int = 6):
    """A public benchmark, the starter's API key, and the launch both carry."""
    request = await _versioned_codex_launch(
        client, session, fake_catalogs, enabled=True, count=count
    )
    base = request("unused")
    credential = await session.scalar(
        sa.select(UserCredential.credential_id).where(UserCredential.user_id == USER)
    )
    return base["dataset_id"], {**base["run"], "credential_id": str(credential)}


def _range(run: dict, first: int, last: int, key: str, **top: object) -> dict:
    """A start or join body over ordinals `first` to `last`."""
    return {
        "from_ordinal": first,
        "to_ordinal": last,
        "idempotency_key": key,
        "run": run,
        **top,
    }
