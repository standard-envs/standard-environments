"""The one place a run group's reasoning-effort label is decided."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CampaignFollowAsk, ConfigurationObservedEfforts
from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_core.harbor.launch_options import provider_row_for_harness

#: What every surface shows when a run left the level to the CLI and its log named none.
DEFAULT_EFFORT_LABEL = "default effort"
_TABLE = ConfigurationObservedEfforts
_UNION: sa.ColumnElement[list[str]] = sa.literal_column(
    "ARRAY(SELECT DISTINCT e FROM unnest("
    "configuration_observed_efforts.efforts || excluded.efforts) AS e ORDER BY e)"
)


def mixed_label(values: Iterable[str]) -> str:
    """Name every value a row spans, the way the leaderboard marks a mixed column."""
    return f"Mixed ({', '.join(sorted(values))})"


def slug_tier(harness: object, model_name: object) -> str | None:
    """The one tier a CLI's model slug fixes (Antigravity's `-high` suffix), if any."""
    row = provider_row_for_harness(harness) if isinstance(harness, str) else None
    if row is None or row.effort_for_slug is None or not isinstance(model_name, str):
        return None
    tiers = row.effort_for_slug(model_name)
    return next(iter(tiers)) if len(tiers) == 1 else None


def logged_levels(
    harness: object, model_name: object, observed: Iterable[str] = ()
) -> set[str]:
    """The levels a configuration ran at: its slug's tier, else what its logs state."""
    tier = slug_tier(harness, model_name)
    return {tier} if tier else set(observed)


def effective_effort(request: str, levels: Iterable[str] = ()) -> str:
    """The level to show for a stored request: an explicit one as requested; a default
    as the level its runs ran at, `Mixed (..)` if they differ, else the shared label."""
    if request != PROVIDER_DEFAULT:
        return request
    ran = set(levels)
    if not ran:
        return DEFAULT_EFFORT_LABEL
    return next(iter(ran)) if len(ran) == 1 else mixed_label(ran)


async def observed_efforts(
    session: AsyncSession, digests: Iterable[str]
) -> dict[str, tuple[str, ...]]:
    """The levels logged for each of these digests, in one indexed read."""
    wanted = sorted(set(digests))
    if not wanted:
        return {}
    rows = await session.execute(
        sa.select(_TABLE.config_digest, _TABLE.efforts).where(
            _TABLE.config_digest.in_(wanted)
        )
    )
    return {digest: tuple(efforts) for digest, efforts in rows}


async def record_observed_efforts(
    session: AsyncSession, digest: str, efforts: Sequence[str]
) -> bool:
    """Add levels to a configuration's row. Reads first and writes only when a level is
    new, so a busy digest takes no row lock; the write itself is a union."""
    new = set(efforts)
    if not new:
        return False
    stored = await session.scalar(
        sa.select(_TABLE.efforts).where(_TABLE.config_digest == digest)
    )
    if stored is not None and new <= set(stored):
        return False
    statement = insert(_TABLE).values(config_digest=digest, efforts=sorted(new))
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[_TABLE.config_digest], set_={"efforts": _UNION}
        )
    )
    # The follow worker marks comparisons and relabels stored dataset rounds after this
    # score writer releases its locks.
    await session.execute(
        sa.insert(CampaignFollowAsk).values(
            job_ids=[], campaign_ids=[], comparison_configs=[digest]
        )
    )
    return True


async def record_default_efforts(
    session: AsyncSession,
    config: Mapping[str, Any] | None,
    digest: str | None,
    efforts: Sequence[str],
) -> bool:
    """Add a trial's levels under its digest when its configuration left the level to
    the CLI, the only kind labelled from logs; True when a level was new."""
    if config and digest and config.get("reasoning_effort") == PROVIDER_DEFAULT:
        return await record_observed_efforts(session, digest, efforts)
    return False
