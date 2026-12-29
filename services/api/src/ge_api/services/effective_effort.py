"""The one place a run group's reasoning-effort label is decided."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import aggregate_order_by, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CampaignFollowAsk,
    ConfigurationObservedEfforts,
    Trial,
    TrialTeamMember,
)
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    explicit_reasoning_effort,
)
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.launch_options import provider_row_for_harness
from ge_core.harbor.team_evidence import LEVEL_SEPARATOR

#: What every surface shows when a run left the level to the CLI and its log named none.
DEFAULT_EFFORT_LABEL = "default effort"
_TABLE = ConfigurationObservedEfforts
_UNION: sa.ColumnElement[list[str]] = sa.literal_column(
    "ARRAY(SELECT DISTINCT e FROM unnest("
    "configuration_observed_efforts.efforts || excluded.efforts) AS e ORDER BY e)"
)

#: What `team_levels` takes of an agent, in its order; every read of one uses this.
SEAT_COLUMNS = (
    TrialTeamMember.planned_cli,
    TrialTeamMember.planned_reasoning,
    TrialTeamMember.observed_cli,
    TrialTeamMember.observed_reasoning,
)


def team_seats_for(trial_id: Any) -> sa.ScalarSelect[Any]:
    """The agents of a trial by name, in the column order team_levels takes."""
    return (
        sa.select(
            sa.func.jsonb_agg(
                aggregate_order_by(
                    sa.func.jsonb_build_array(*SEAT_COLUMNS), TrialTeamMember.seat_name
                )
            )
        )
        .where(TrialTeamMember.trial_id == trial_id)
        .correlate(Trial)
        .scalar_subquery()
    )


TEAM_SEATS = team_seats_for(Trial.trial_id)


def team_levels(
    seats: Iterable[Sequence[str | None]] | None, logged: object
) -> list[str]:
    """The levels of a trial's agents, each as `SEAT_COLUMNS`: as it ran, else as
    planned, else a default. *logged* is the trial's own `_ge_reasoning_efforts`."""
    levels: list[str] = []
    for cli, planned, ran_cli, ran in seats or ():
        # A CLI can have levels no other has, so each value is judged by its own.
        known = (
            [
                level
                for level in (named or "").split(LEVEL_SEPARATOR)
                if explicit_reasoning_effort(
                    harness=harness or TEAM_HARNESS, value=level
                )
            ]
            for harness, named in ((ran_cli or cli, ran), (cli, planned))
        )
        own = next(filter(None, known), [])
        # Review finding (default by the CLI that ran) shown invalid: an agent with no
        # plan would claim a default nobody planned, and no script swaps for a model.
        if not own and planned is None and cli and cli != "script":
            own = [PROVIDER_DEFAULT]
        levels += [level for level in own if level not in levels]
    # A row stored before each agent had its log's level leaves that level over here.
    # Review finding (show it beside a plan too) shown invalid: such a row does not say
    # whose log named it, so an agent with a plan keeps that plan.
    rest = [
        level
        for level in (logged if isinstance(logged, (list, tuple)) else ())
        if level not in levels
    ]
    if rest and (not levels or PROVIDER_DEFAULT in levels):
        return [level for level in levels if level != PROVIDER_DEFAULT] + rest
    return levels


def observed_team_levels(
    seats: Iterable[Sequence[str | None]], logged: Iterable[str]
) -> tuple[str, ...]:
    """A digest keeps observed levels and logs. A later read can correct a plan."""
    observed = team_levels(
        ((None, None, ran_cli or cli, ran) for cli, _, ran_cli, ran in seats), None
    )
    return tuple(sorted((set(observed) | set(logged)) - {PROVIDER_DEFAULT}))


def team_effort_label(levels: Iterable[str]) -> str | None:
    """What a page shows for a team's *levels*; None when nothing is known of any."""
    known = set(levels)
    return effective_effort(PROVIDER_DEFAULT, known) if known else None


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
    # A team's levels can hold the default of an agent nobody set one for.
    ran = {effective_effort(level) for level in levels}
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
