"""Find the task families a reward map row covers and report their before and after."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Task, Trial, TrialOutcome
from ge_api.services.reward_rules import reward_keys
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.score_projection import compute_family


@dataclass(frozen=True)
class RescoreDelta:
    """One reward map key's stored trials against a fresh projection of them."""

    key: str
    trials: int
    changed: int
    mean_before: float | None
    mean_after: float | None
    solved_before: int
    solved_after: int


async def mapped_families(session: AsyncSession) -> dict[tuple[str, str], str]:
    """Every task family with runs whose tasks match a reward map key, with that key."""
    runs = sa.or_(
        Task.task_id.in_(sa.select(Trial.task_id)),
        Task.task_id.in_(
            sa.select(JobSubmission.task_id).where(
                JobSubmission.kind == HARBOR_RUN_KIND
            )
        ),
    )
    tasks = (
        await session.execute(sa.select(Task.task_id, Task.org, Task.name).where(runs))
    ).all()
    keys = await reward_keys(session, [task_id for task_id, _, _ in tasks])
    found: dict[tuple[str, str], str] = {}
    # Review (#1265): one key per family; no family has versions on different reward
    # map keys (2026-10-28), so no version's trials are reported under another's key.
    for task_id, org, name in tasks:
        if (key := keys[task_id]) is not None:
            found[(org, name)] = key
    return found


def _mean(values: list[float]) -> float | None:
    """The mean of *values*, or None for none."""
    return sum(values) / len(values) if values else None


async def rescore_report(
    scope: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    families: dict[tuple[str, str], str],
) -> list[RescoreDelta]:
    """Per reward map key: stored score and solved counts against a fresh projection,
    writing nothing; each family is read in its own *scope* transaction."""
    before: dict[str, dict[UUID, tuple[float | None, bool | None]]] = defaultdict(dict)
    after: dict[str, dict[UUID, tuple[float | None, bool | None]]] = defaultdict(dict)
    for (org, name), key in sorted(families.items()):
        async with scope() as session:
            stored = await session.execute(
                sa.select(
                    TrialOutcome.trial_id,
                    TrialOutcome.score_reward,
                    TrialOutcome.solved,
                ).where(TrialOutcome.task_org == org, TrialOutcome.task_name == name)
            )
            for trial_id, score, solved in stored:
                before[key][trial_id] = (score, solved)
            fresh = await compute_family(session, org, name)
        for trial_id, row in fresh.outcomes.items():
            after[key][trial_id] = (row["score_reward"], row["solved"])
    report = []
    for key in sorted(set(families.values())):
        old, new = before[key], after[key]
        scores_old = [s for s, _ in old.values() if s is not None]
        scores_new = [s for s, _ in new.values() if s is not None]
        report.append(
            RescoreDelta(
                key=key,
                trials=len(new),
                changed=sum(1 for t in new if old.get(t) != new[t]),
                mean_before=_mean(scores_old),
                mean_after=_mean(scores_new),
                solved_before=sum(1 for _, s in old.values() if s),
                solved_after=sum(1 for _, s in new.values() if s),
            )
        )
    return report
