"""A board's figures by sector: each task's primary term on a taxonomy axis, per run
group, from the board's own task cells (plan `2026-11-03-sector-analytics-plan.md`).
Sector names come from `TAXONOMY_REGISTRY` rows; no term is named in this module."""

from __future__ import annotations

import math
import zlib
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from uuid import UUID

import numpy as np
import sqlalchemy as sa
from scipy import stats as scipy_stats

from ge_api.db.base import uuid_array
from ge_api.db.tables import Task, TaskTaxonomyAssignment, TrialOutcome
from ge_api.services.analyze_statistics import (
    FLAT,
    benjamini_hochberg,
    family_p,
    mean_interval,
    pair,
)
from ge_api.services.metric_registry import MEDIAN_KEYS
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

#: Fewer tasks than this make a sector thin: shown, never ranked, marked or balanced.
THIN = 5
#: The section shows when this many tasks carry a domain and `GATE_SECTORS` domains
#: hold `THIN` or more; 4 of 14 stored group boards qualified (2026-11-03).
GATE_TASKS, GATE_SECTORS = 30, 3
#: The false discovery rate under which a sector is marked strong or weak, or another
#: leader there is taken as real.
MARK_Q = 0.10
#: Shuffles behind each sector's p. The smallest p is 1 in 10,000, so on an axis of more
#: than about 1,000 tests one real mark alone cannot show (RandomBench has 224).
DRAWS = 20_000
#: Shuffles held at once: 3 MB on 362 tasks, and faster than all of them together.
BLOCK = 1_000
#: The measures a sector figure is given for, where the board holds them.
KEYS = (
    "reward",
    "cost_usd",
    "wall_seconds",
    "agent_execution_seconds",
    "output_tokens",
    "agent_failure",
)


def select_label_task_ids(
    ran_versions: Iterable[tuple[str, str, int, UUID]],
    listed_versions: Iterable[tuple[str, str, int, UUID]] = (),
) -> dict[str, UUID]:
    """Each counted family's label task id: newest listed version, else newest ran."""
    ran: dict[tuple[str, str], tuple[int, UUID]] = {}
    for org, name, version, task_id in ran_versions:
        key = (org, name)
        if key not in ran or (version, task_id) > ran[key]:
            ran[key] = (version, task_id)
    listed: dict[tuple[str, str], tuple[int, UUID]] = {}
    for org, name, version, task_id in listed_versions:
        key = (org, name)
        if key not in listed or (version, task_id) > listed[key]:
            listed[key] = (version, task_id)
    return {
        f"{org}/{name}": (listed[(org, name)][1] if (org, name) in listed else task_id)
        for (org, name), (_, task_id) in ran.items()
    }


def labels_query(
    trials: Sequence[str | UUID],
    taxonomy_version: str,
    listed: sa.Select[tuple[UUID]] | None = None,
) -> sa.Select[tuple[str, str, str, bool]]:
    """Each counted family's labels on its newest visible listed version, else newest
    ran version."""
    trial_ids = [t if isinstance(t, UUID) else UUID(t) for t in trials]
    ran = (
        sa.select(
            TrialOutcome.task_org.label("org"),
            TrialOutcome.task_name.label("name"),
            TrialOutcome.task_id.label("task_id"),
        )
        .join(Task, Task.task_id == TrialOutcome.task_id)
        .where(TrialOutcome.trial_id == sa.any_(uuid_array(trial_ids)))
        .distinct(TrialOutcome.task_org, TrialOutcome.task_name)
        .order_by(
            TrialOutcome.task_org,
            TrialOutcome.task_name,
            Task.version.desc(),
            Task.task_id.desc(),
        )
        .cte("ran")
    )
    if listed is not None:
        listed_ids = listed.subquery("listed_ids")
        current = (
            sa.select(
                Task.org.label("org"),
                Task.name.label("name"),
                Task.task_id.label("task_id"),
            )
            .join(listed_ids, Task.task_id == listed_ids.c.task_id)
            .distinct(Task.org, Task.name)
            .order_by(Task.org, Task.name, Task.version.desc(), Task.task_id.desc())
            .cte("listed")
        )
        chosen = (
            sa.select(
                (ran.c.org + "/" + ran.c.name).label("task"),
                sa.func.coalesce(current.c.task_id, ran.c.task_id).label("task_id"),
            )
            .select_from(ran)
            .outerjoin(
                current,
                sa.and_(current.c.org == ran.c.org, current.c.name == ran.c.name),
            )
            .cte("chosen")
        )
    else:
        chosen = (
            sa.select(
                (ran.c.org + "/" + ran.c.name).label("task"),
                ran.c.task_id.label("task_id"),
            )
            .select_from(ran)
            .cte("chosen")
        )
    return (
        sa.select(
            chosen.c.task,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
            TaskTaxonomyAssignment.is_primary,
        )
        .select_from(chosen)
        .join(
            TaskTaxonomyAssignment,
            sa.and_(
                TaskTaxonomyAssignment.task_id == chosen.c.task_id,
                TaskTaxonomyAssignment.taxonomy_version == taxonomy_version,
            ),
        )
    )


class Label:
    """One task's terms on one axis: its primary, and every term it carries."""

    __slots__ = ("primary", "terms")

    def __init__(self) -> None:
        """No primary and no terms yet."""
        self.primary: str | None = None
        self.terms: set[str] = set()


def labels_by_axis(rows: Iterable[Any]) -> dict[str, dict[str, Label]]:
    """`LABELS` rows as axis, then task, to that task's `Label`."""
    out: dict[str, dict[str, Label]] = defaultdict(dict)
    for row in rows:
        label = out[row.axis].setdefault(row.task, Label())
        label.terms.add(row.term_key)
        if row.is_primary:
            label.primary = row.term_key
    return out


def term_label(axis: TaxonomyAxis, key: str) -> str:
    """A term's label from the registry, or its key when the registry has no row."""
    term = TAXONOMY_REGISTRY.term(axis, key)
    return term.label if term else key


def _seed(*parts: str) -> int:
    """A seed fixed by its parts, so every build of a board draws the same shuffles."""
    return zlib.crc32("|".join(parts).encode())


def _shuffled(
    values: np.ndarray, member: np.ndarray, seed: int
) -> tuple[np.ndarray, np.ndarray]:
    """Per sector, its tasks' mean less the other tasks' and the two-sided p of that gap
    with *values* shuffled between tasks; *member* is tasks by sectors, 1 inside."""
    inside, total = member.sum(axis=0), values.sum()

    def gap(held: np.ndarray) -> np.ndarray:
        """The gap of each sector whose tasks sum to *held*."""
        return held / inside - (total - held) / (len(values) - inside)

    diff = gap(values @ member)
    rng = np.random.default_rng(seed)
    block = np.tile(values, (BLOCK, 1))
    below = above = np.zeros(len(inside))
    for _ in range(DRAWS // BLOCK):
        drawn = gap(rng.permuted(block, axis=1) @ member)
        below = below + (drawn <= diff + FLAT).sum(axis=0)
        above = above + (drawn >= diff - FLAT).sum(axis=0)
    # The real order counts as one shuffle, so a p is never 0.
    return diff, np.minimum(1.0, 2 * (1 + np.minimum(below, above)) / (DRAWS + 1))


def _axis(
    axis: TaxonomyAxis,
    labels: Mapping[str, Label],
    cells: Mapping[tuple[str, str, str], float],
    tasks: Sequence[str],
    configs: Sequence[str],
    compared: Sequence[str],
    common: Sequence[str],
) -> dict[str, Any]:
    """One axis's composition, sector cells, strong and weak marks, ranks and the
    sector-balanced score; a task without a primary counts in each term it carries."""
    primaries = any(label.primary for label in labels.values())
    members: dict[str, list[str]] = defaultdict(list)
    for task in tasks:
        label = labels.get(task)
        if label is None:
            continue
        for term in [label.primary] if primaries and label.primary else label.terms:
            if term:
                members[term].append(task)
    order = {t.key: i for i, t in enumerate(TAXONOMY_REGISTRY.terms_for(axis))}
    terms = sorted(members, key=lambda k: (-len(members[k]), order.get(k, 99)))
    thin = {t for t in terms if len(members[t]) < THIN}

    def value(config: str, key: str, among: Iterable[str]) -> np.ndarray:
        """The config's task means of *key* over the tasks *among* it covers."""
        found = (cells.get((config, task, key)) for task in among)
        return np.array([x for x in found if x is not None], dtype=float)

    out_cells = []
    tests: list[tuple[str, str, float, float, int]] = []
    for config in configs:
        for term in terms:
            for key in KEYS:
                xs = value(config, key, members[term])
                if not len(xs):
                    continue
                cell = {
                    "config": config,
                    "term": term,
                    "key": key,
                    # The registry's aggregate, as a run group's own `value` is.
                    "value": float(np.median(xs) if key in MEDIAN_KEYS else xs.mean()),
                    "mean": float(xs.mean()),
                    "n_tasks": int(len(xs)),
                    "sd": float(xs.std(ddof=1)) if len(xs) > 1 else None,
                }
                if key == "reward":
                    # The t interval a group's own reward has. On five tasks it held
                    # the mean 89% of the time, a bootstrap 84% (2026-12-22).
                    lo, hi = (
                        mean_interval(cell["mean"], cell["sd"], len(xs))
                        if len(xs) >= THIN
                        else (None, None)
                    )
                    cell |= {"lo": lo, "hi": hi}
                out_cells.append(cell)
        # Strong or weak against the run group's own other tasks.
        ran = [t for t in tasks if cells.get((config, t, "reward")) is not None]
        within = {t: set(members[t]).intersection(ran) for t in terms}
        mine = [t for t in terms if THIN <= len(within[t]) <= len(ran) - THIN]
        if mine:
            member = np.array(
                [[t in within[m] for m in mine] for t in ran], dtype=float
            )
            diffs, ps = _shuffled(
                value(config, "reward", ran), member, _seed("mark", config, axis)
            )
            for term, diff, p in zip(mine, diffs, ps, strict=True):
                tests.append((config, term, float(diff), float(p), len(mine)))
    # Corrected once over the axis, the table a reader sees. With RandomBench's tasks
    # shuffled between sectors, a bootstrap marked 60 of 60 boards, this 38 of 300.
    qs = benjamini_hochberg([p for _, _, _, p, _ in tests]) if tests else []
    marks = [
        {
            "config": config,
            "term": term,
            "diff": diff,
            "p": p,
            "q": q,
            "mark": ("strong" if diff > 0 else "weak") if q < MARK_Q else None,
            "contrasts": contrasts,
        }
        for (config, term, diff, p, contrasts), q in zip(tests, qs, strict=True)
    ]
    # Ranks on the tasks every compared group covers in a sector, against the overall
    # on the tasks they all cover, so a task one group alone ran moves neither order.
    overall = {c: value(c, "reward", common) for c in compared}
    totals = {c: float(overall[c].mean()) if len(overall[c]) else 0.0 for c in compared}
    ranked_all = sorted(compared, key=lambda c: -totals[c])
    top = _leaders(totals) if totals else set()
    ranks: list[dict[str, Any]] = []
    leads: list[tuple[dict[str, Any], float]] = []
    balanced: dict[str, list[float]] = defaultdict(list)
    for term in terms:
        shared = [
            t
            for t in members[term]
            if all(cells.get((c, t, "reward")) is not None for c in compared)
        ]
        if term in thin or len(shared) < THIN or len(compared) < 2:
            continue
        means = {c: float(value(c, "reward", shared).mean()) for c in compared}
        for c in compared:
            balanced[c].append(means[c])
        order_s = sorted(compared, key=lambda c: -means[c])
        # On the values, not positions: tau-b counts a tie as a tie, not as an order.
        tau = scipy_stats.kendalltau(
            [totals[c] for c in compared], [means[c] for c in compared]
        ).statistic
        best = _leaders(means)
        row = {
            "term": term,
            "order": order_s,
            "shared": len(shared),
            "tau": None if np.isnan(tau) else float(tau),
            "leaders": [c for c in compared if c in best],
            "reversal": False,
        }
        ranks.append(row)
        if top.isdisjoint(best):
            on = {c: {t: cells[(c, t, "reward")] for t in shared} for c in best | top}
            # Among tied leaders the weakest pair counts, so each is really ahead.
            tested = [pair(a, b, on) for a in best for b in top]
            leads.append((row, max(family_p(r) for r in tested if r)))
    # Not a bootstrap: on RandomBench (16 groups), rewards shuffled so no lead was real,
    # a paired one said yes on 83% of 400 boards and this t test on 9% (2026-12-22).
    held = benjamini_hochberg([p for _, p in leads]) if leads else []
    for (row, _), q in zip(leads, held, strict=True):
        row["reversal"] = q < MARK_Q
    return {
        "axis": str(axis),
        "primaries": primaries,
        # A tab loaded before the web stopped reading `low_confidence` and `also`
        # fails on its next rebuilt board until it reloads.
        "terms": [
            {
                "key": t,
                "label": term_label(axis, t),
                "tasks": len(members[t]),
                "thin": t in thin,
                "task_keys": members[t],
            }
            for t in terms
        ],
        "unlabelled": sum(
            task not in labels or not labels[task].terms for task in tasks
        ),
        "cells": out_cells,
        "marks": marks,
        "ranks": ranks,
        "overall_order": ranked_all,
        "balanced": [
            {
                "config": c,
                "micro": float(overall[c].mean()) if len(overall[c]) else None,
                "macro": float(np.mean(xs)),
                "sectors": len(xs),
            }
            for c, xs in balanced.items()
        ],
    }


def board_sectors(
    rows: Iterable[Any],
    cells: Sequence[Mapping[str, Any]],
    tasks: Sequence[str],
    configs: Sequence[str],
    compared: Sequence[str],
    common: Sequence[str],
) -> dict[str, Any]:
    """The board's sector section from its `LABELS` rows and cells, or the gate's
    reason when too few of its tasks carry a domain; *common* are the compared groups'
    shared tasks."""
    by_axis = labels_by_axis(rows)
    domains = by_axis.get(TaxonomyAxis.DOMAIN, {})
    counts: dict[str, int] = defaultdict(int)
    for task in tasks:
        if task in domains and domains[task].primary:
            counts[domains[task].primary] += 1  # type: ignore[index]
    labelled = sum(counts.values())
    full = sum(n >= THIN for n in counts.values())
    gate = {
        "tasks": len(tasks),
        "labelled": labelled,
        "sectors": full,
        "min_tasks": GATE_TASKS,
        "min_sectors": GATE_SECTORS,
        "thin": THIN,
    }
    if labelled < GATE_TASKS or full < GATE_SECTORS:
        return {"gate": gate | {"ok": False}, "axes": [], "cross": []}
    values = {(c["config"], c["task"], c["key"]): c["mean"] for c in cells}
    axes = []
    for axis in TAXONOMY_REGISTRY.axes:
        labels = by_axis.get(axis, {})
        carried = sum(bool(labels.get(t) and labels[t].terms) for t in tasks)
        # An axis is offered when half the board's tasks carry one of its terms.
        if 2 * carried >= len(tasks):
            axes.append(_axis(axis, labels, values, tasks, configs, compared, common))
    capabilities = by_axis.get(TaxonomyAxis.CAPABILITY, {})
    pairs: dict[tuple[str, str], list[str]] = defaultdict(list)
    for task in tasks:
        d, c = domains.get(task), capabilities.get(task)
        if d and c and d.primary and c.primary:
            pairs[(d.primary, c.primary)].append(task)
    cross = [
        {
            "domain": d,
            "capability": c,
            "tasks": len(ts),
            "cells": [
                {"config": k, "mean": float(np.mean(xs)), "n_tasks": len(xs)}
                for k in configs
                if (
                    xs := [
                        values[(k, t, "reward")]
                        for t in ts
                        if (k, t, "reward") in values
                    ]
                )
            ],
        }
        # Largest first, ties by key, so equal pairs keep one order across builds.
        for (d, c), ts in sorted(pairs.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        if len(ts) >= THIN
    ]
    return {"gate": gate | {"ok": True}, "axes": axes, "cross": cross}


def _leaders(values: dict[str, float]) -> set[str]:
    """The run groups that share the top value, so a tie for first is no reversal."""
    top = max(values.values())
    return {c for c, v in values.items() if math.isclose(v, top, abs_tol=1e-12)}
