"""A board's figures by sector: each task's primary term on a taxonomy axis, per run
group, from the board's own task cells (plan `2026-11-03-sector-analytics-plan.md`).
Sector names come from `TAXONOMY_REGISTRY` rows; no term is named in this module."""

from __future__ import annotations

import math
import zlib
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import numpy as np
from scipy import stats as scipy_stats

from ge_api.services.analyze_statistics import RESAMPLES, benjamini_hochberg
from ge_core.task_taxonomy import (
    TAXONOMY_CONFIDENCE_BAR,
    TAXONOMY_REGISTRY,
    TaxonomyAxis,
)

#: Fewer tasks than this make a sector thin: shown, never ranked, marked or balanced.
THIN = 5
#: The section shows when this many tasks carry a domain and `GATE_SECTORS` domains
#: hold `THIN` or more; 4 of 14 stored group boards qualified (2026-11-03).
GATE_TASKS, GATE_SECTORS = 30, 3
#: The false discovery rate under which a sector is marked strong or weak.
MARK_Q = 0.10
#: The measures a sector figure is given for, where the board holds them.
KEYS = (
    "reward",
    "cost_usd",
    "wall_seconds",
    "agent_execution_seconds",
    "output_tokens",
    "agent_failure",
)

#: Each counted task's labels on the newest task version among its counted trials.
LABELS = """
WITH ran AS (
  SELECT DISTINCT ON (o.task_org, o.task_name)
         o.task_org || '/' || o.task_name AS task, o.task_id
    FROM trial_outcomes o JOIN tasks t ON t.task_id = o.task_id
   WHERE o.trial_id = ANY(CAST(:trials AS uuid[]))
   ORDER BY o.task_org, o.task_name, t.version DESC)
SELECT ran.task, a.axis, a.term_key, a.is_primary, a.confidence
  FROM ran JOIN task_taxonomy_assignments a
    ON a.task_id = ran.task_id AND a.taxonomy_version = :taxonomy_version
"""


class Label:
    """One task's terms on one axis: its primary, and every term it carries."""

    __slots__ = ("primary", "confidence", "terms")

    def __init__(self) -> None:
        """No primary and no terms yet."""
        self.primary: str | None = None
        self.confidence = 1.0
        self.terms: set[str] = set()


def labels_by_axis(rows: Iterable[Any]) -> dict[str, dict[str, Label]]:
    """`LABELS` rows as axis, then task, to that task's `Label`."""
    out: dict[str, dict[str, Label]] = defaultdict(dict)
    for row in rows:
        label = out[row.axis].setdefault(row.task, Label())
        label.terms.add(row.term_key)
        if row.is_primary:
            label.primary, label.confidence = row.term_key, float(row.confidence)
    return out


def term_label(axis: TaxonomyAxis, key: str) -> str:
    """A term's label from the registry, or its key when the registry has no row."""
    term = TAXONOMY_REGISTRY.term(axis, key)
    return term.label if term else key


def _seed(*parts: str) -> int:
    """A seed fixed by its parts, so one sector's draws never move with another's."""
    return zlib.crc32("|".join(parts).encode())


def _interval(values: np.ndarray, seed: int) -> tuple[float | None, float | None]:
    """A 95% bootstrap interval of the mean of *values*, none under two values."""
    if len(values) < 2:
        return None, None
    rng = np.random.default_rng(seed)
    means = values[rng.integers(0, len(values), (RESAMPLES, len(values)))].mean(axis=1)
    return float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))


def _contrast(inside: np.ndarray, rest: np.ndarray, seed: int) -> tuple[float, float]:
    """The mean of *inside* less the mean of *rest*, and its two-sided bootstrap p."""
    diff = float(inside.mean() - rest.mean())
    rng = np.random.default_rng(seed)
    a = inside[rng.integers(0, len(inside), (RESAMPLES, len(inside)))].mean(axis=1)
    b = rest[rng.integers(0, len(rest), (RESAMPLES, len(rest)))].mean(axis=1)
    d = a - b
    p = 2 * min(float((d <= 0).mean()), float((d >= 0).mean()))
    return diff, min(p, 1.0)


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

    out_cells, marks = [], []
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
                    "mean": float(xs.mean()),
                    "n_tasks": int(len(xs)),
                    "sd": float(xs.std(ddof=1)) if len(xs) > 1 else None,
                }
                if key == "reward":
                    lo, hi = _interval(xs, _seed(config, axis, term))
                    cell |= {"lo": lo, "hi": hi}
                out_cells.append(cell)
        # Strong or weak against the run group's own other tasks, BH over its sectors.
        mine = [t for t in terms if t not in thin]
        tests = []
        for term in mine:
            inside = value(config, "reward", members[term])
            rest = value(
                config, "reward", [t for t in tasks if t not in set(members[term])]
            )
            if len(inside) >= THIN and len(rest) >= THIN:
                diff, p = _contrast(inside, rest, _seed("mark", config, axis, term))
                tests.append((term, diff, p))
        qs = benjamini_hochberg([p for _, _, p in tests]) if tests else []
        for (term, diff, p), q in zip(tests, qs, strict=True):
            mark = ("strong" if diff > 0 else "weak") if q < MARK_Q else None
            marks.append(
                {
                    "config": config,
                    "term": term,
                    "diff": diff,
                    "p": p,
                    "q": q,
                    "mark": mark,
                    "contrasts": len(tests),
                }
            )
    # Ranks on the tasks every compared group covers in a sector, against the overall
    # on the tasks they all cover, so a task one group alone ran moves neither order.
    overall = {c: value(c, "reward", common) for c in compared}
    totals = {c: float(overall[c].mean()) if len(overall[c]) else 0.0 for c in compared}
    ranked_all = sorted(compared, key=lambda c: -totals[c])
    ranks: list[dict[str, Any]] = []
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
        ranks.append(
            {
                "term": term,
                "order": order_s,
                "shared": len(shared),
                "tau": None if np.isnan(tau) else float(tau),
                "reversal": _leaders(totals).isdisjoint(_leaders(means)),
            }
        )
    return {
        "axis": str(axis),
        "primaries": primaries,
        "terms": [
            {
                "key": t,
                "label": term_label(axis, t),
                "tasks": len(members[t]),
                "thin": t in thin,
                "task_keys": members[t],
                # Review finding (nothing reads these two) does not hold yet: a tab on
                # the web before 2026-11-13 requires both in its zod schema, and its
                # board `parse` throws without them, so they stay until the web that
                # stopped reading them is deployed.
                "low_confidence": sum(
                    labels[k].confidence < TAXONOMY_CONFIDENCE_BAR for k in members[t]
                ),
                # Tasks that carry the term but are not counted in it, as a secondary.
                "also": sum(t in labels[k].terms for k in tasks if k in labels)
                - len(members[t]),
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
