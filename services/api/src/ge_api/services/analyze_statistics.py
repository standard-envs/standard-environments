"""Inferential statistics for one Analyze group, from its stored per-trial values; pure
functions over rows, so the caller owns reading and storing them."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Collection, Container, Iterable, Mapping, Sequence
from decimal import Decimal
from itertools import combinations, permutations
from typing import Any, NamedTuple

import numpy as np
from scipy import optimize, special, stats
from scipy.spatial.distance import jensenshannon

#: Fixed seed, so a recomputation of unchanged rows stores identical intervals.
SEED = 20261023
#: Bootstrap resamples for every interval and rank distribution.
RESAMPLES = 4000
#: Pass lines a fractional reward is cut at; 0.5 is the board's default.
PASS_TAUS = (0.3, 0.5, 0.7)
#: The share-of-tasks curve's x axis: every 0.05 from 0 to 1.
COVER_TAUS = tuple(round(x, 2) for x in np.arange(0.0, 1.0001, 0.05))
#: A task a configuration solves with mean reward at or above this is a stable solve.
STABLE_SOLVE = 0.85
#: A task is saturated when the field's mean sits at either end or barely differs.
SATURATED_HIGH, SATURATED_LOW, SATURATED_SPREAD = 0.9, 0.1, 0.05
#: Spread under which scores count as equal; a correlation over them is undefined.
FLAT = 1e-9
#: Correlation at which two tasks are called possible duplicates, if significant.
DUPLICATE_R = 0.9
#: Significance level of each per-task and per-pair correlation test, once corrected.
ALPHA = 0.05
#: Most orderings a correlation test counts exactly: all 5,040 of seven groups (24,531
#: pairs in 0.79 s, 2026-11-03). More groups take the t test, held to the tie floor.
EXACT_ORDERINGS = 5040
#: Seeded orderings that estimate the chance count above EXACT_ORDERINGS: an expected
#: count tolerates their sampling error, where a test's p floor of 1/1000 would not.
SAMPLED_ORDERINGS = 999
#: Power the smallest detectable gap is stated at, for a two-sided 5% paired t test.
POWER = 0.80
#: Tool-class shares compared across attempts for action consistency.
SHARES = ("share_read", "share_search", "share_edit", "share_run", "share_other")
#: Per-trial resources whose spread across attempts measures resource consistency.
RESOURCES = ("cost_usd", "wall_seconds", "tool_calls")


class TrialValue(NamedTuple):
    """One stored value of one trial, under the configuration that ran it."""

    config: str
    task: str
    key: str
    value: float | None
    trial: str


def mean_interval(mean: Any, sd: Any, n: int) -> tuple[float | None, float | None]:
    """95% Student t interval of a mean over `n` task means; none below two tasks."""
    if n < 2 or mean is None or sd is None:
        return None, None
    half = float(stats.t.ppf(0.975, n - 1)) * float(sd) / math.sqrt(n)
    return num(float(mean) - half), num(float(mean) + half)


def num(value: Any) -> float | None:
    """A JSON-safe float: NaN and infinities become None."""
    if value is None:
        return None
    number = float(value)
    return None if math.isnan(number) or math.isinf(number) else number


# Review finding (PR 13) shown invalid: `_correlation_rows` is the one producer, and its
# tests (float32 and 64, NaN, infinity, each fixture) hold that it adds only JSON ones.
class Plain(list[Any]):
    """A list built to hold only JSON values, so `clean` hands it back unwalked."""


def clean(value: Any) -> Any:
    """Recursively turn NaN, infinities, decimals and numpy scalars into JSON values;
    a `Plain` list is kept as it is."""
    if isinstance(value, Mapping):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return value if isinstance(value, Plain) else [clean(v) for v in value]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating, Decimal)):
        return num(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def holm(pvals: Sequence[float]) -> list[float]:
    """Holm step-down adjusted p-values, in the input order."""
    adjusted = np.empty(len(pvals))
    running = 0.0
    for rank, i in enumerate(np.argsort(pvals)):
        running = max(running, min(1.0, (len(pvals) - rank) * pvals[i]))
        adjusted[i] = running
    return adjusted.tolist()


def benjamini_hochberg(pvals: Sequence[float]) -> list[float]:
    """Benjamini-Hochberg false-discovery-rate adjusted p-values, in the input order."""
    p = np.asarray(pvals, dtype=float)
    m = len(p)
    order = np.argsort(p)
    scaled = p[order] * m / np.arange(1, m + 1)
    adjusted = np.empty(m)
    adjusted[order] = np.minimum(1.0, np.minimum.accumulate(scaled[::-1])[::-1])
    return adjusted.tolist()


def _r_pvalue(r: Any, n: int) -> Any:
    """Two-sided p of Pearson r over `n` points under no correlation (t at n - 2)."""
    with np.errstate(invalid="ignore", divide="ignore"):
        r = np.clip(np.asarray(r, dtype=float), -1.0, 1.0)
        t = r * np.sqrt((n - 2) / (1 - np.square(r)))
    return 2 * stats.t.sf(np.abs(t), n - 2)


def _standard(rows: np.ndarray) -> np.ndarray:
    """Each row centred and scaled to unit length, so a dot product is Pearson r."""
    centred = rows - rows.mean(axis=1, keepdims=True)
    return centred / np.linalg.norm(centred, axis=1, keepdims=True)


def _tie_floor(rows: np.ndarray) -> np.ndarray:
    """Per row, the smallest two-sided p an ordering test gives it: the orderings that
    keep it, twice over when it is symmetric and an ordering reflects it (r = -1)."""
    k = rows.shape[1]
    ordered = np.sort(rows, axis=1)
    starts = np.ones(rows.shape, dtype=bool)
    starts[:, 1:] = np.diff(ordered, axis=1) > FLAT
    runs = np.cumsum(starts, axis=1) - 1
    slot = np.arange(len(rows))[:, None] * k + runs
    counts = np.bincount(slot.ravel(), minlength=rows.size).reshape(rows.shape)
    kept = np.exp(special.gammaln(counts + 1).sum(axis=1) - special.gammaln(k + 1))
    centre = ordered.mean(axis=1, keepdims=True)
    mirrored = np.all(np.abs(ordered + ordered[:, ::-1] - 2 * centre) <= FLAT, axis=1)
    return np.minimum(1.0, kept * np.where(mirrored, 2, 1))


# Review finding (PR 13) shown invalid: no production call passes `want_hits=False` here
# (the seeded count runs `_pair_shares`), but both `shares` take it as one contract, and
# `test_counting_every_pair_together...` in the parity tests runs this one with it.
def _ordering_shares(
    zx: np.ndarray,
    zy: np.ndarray,
    observed: np.ndarray,
    order: np.ndarray,
    threshold: float | None,
    want_hits: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """Per row, the share of *order*'s orderings of `zy` whose |r| reaches the observed
    |r| (when wanted), and the share whose r reaches `threshold`."""
    k = zx.shape[1]
    hits, reach = np.zeros(len(zx)), np.zeros(len(zx))
    step = max(1, 2_000_000 // (len(order) * k))
    for lo in range(0, len(zx), step):
        r = np.einsum("pk,pok->po", zx[lo : lo + step], zy[lo : lo + step][:, order])
        if want_hits:
            hits[lo : lo + step] = (
                np.abs(r) >= np.abs(observed[lo : lo + step, None]) - 1e-12
            ).sum(1)
        if threshold is not None:
            reach[lo : lo + step] = (r >= threshold - 1e-12).sum(1)
    return hits / len(order), reach / len(order)


def _pair_shares(
    x: np.ndarray,
    i: np.ndarray,
    j: np.ndarray,
    observed: np.ndarray,
    order: np.ndarray,
    threshold: float | None,
    want_hits: bool = True,
) -> tuple[np.ndarray, np.ndarray]:
    """`_ordering_shares` for the row pairs x[i], x[j]: a matrix product per slab of
    orderings gives every pair's r at once, with no row gathered per ordering."""
    used = np.unique(np.concatenate([i, j]))
    at = np.full(len(x), -1)
    at[used] = np.arange(len(used))
    z = _standard(x[used])
    zt = np.ascontiguousarray(z.T)
    pi, pj, n = at[i], at[j], len(used)
    # Review finding (PR 13) shown invalid: peak memory equals the per-pair count's
    # (429 MB at 1,000 tasks, tracemalloc), as both gather the pair rows, and the
    # time falls from 4.4 s to 1.2 s.
    # Pairs not asked for keep an unreachable bar, and are never read back.
    bar = np.full((n, n), np.inf)
    bar[pi, pj] = np.abs(observed) - 1e-12
    hits, reach = np.zeros((n, n), dtype=np.int32), np.zeros((n, n), dtype=np.int32)
    step = max(1, 600_000 // max(1, n * n))
    for lo in range(0, len(order), step):
        r = np.matmul(z, zt[order[lo : lo + step]])
        if want_hits:
            hits += (np.abs(r) >= bar).sum(0, dtype=np.int32)
        if threshold is not None:
            reach += (r >= threshold - 1e-12).sum(0, dtype=np.int32)
    return hits[pi, pj] / len(order), reach[pi, pj] / len(order)


def _correlation_p(
    x: np.ndarray,
    y: np.ndarray,
    threshold: float | None = None,
    shares: Callable[..., tuple[np.ndarray, np.ndarray]] = _ordering_shares,
) -> tuple[np.ndarray, np.ndarray]:
    """Two-sided p of Pearson r between matched rows of `x` and `y` (rows by groups),
    and each row's chance of reaching `threshold` when group order means nothing."""
    k = x.shape[1]
    zx, zy = _standard(x), _standard(y)
    observed = np.einsum("pk,pk->p", zx, zy)
    if math.factorial(k) <= EXACT_ORDERINGS:
        # Every ordering, counted exactly: a t test reads two five-group rows scored
        # 1, 1, 0, 0, 0 alike as p = 0, where 12 of the 120 orderings give them.
        order = np.array(list(permutations(range(k))))
        return shares(zx, zy, observed, order, threshold)
    # The t test gives p = 0 for two 14-group rows only one group solved (r = 1);
    # the orderings give 1/14, so t is held to that tie floor. Review finding (PR 1437):
    # on the 8-to-17-group stored boards, t sits within 26% of a 100,000-ordering tail,
    # moving three tasks across Benjamini-Hochberg's line both ways (2026-11-03).
    p = np.maximum(_r_pvalue(observed, k), np.maximum(_tie_floor(x), _tie_floor(y)))
    if threshold is None:
        return p, np.zeros(len(x))
    # The chance count is an expectation, so seeded orderings estimate it with ties.
    draws = np.random.default_rng(0).random((SAMPLED_ORDERINGS, k))
    order = np.argsort(draws, axis=1)
    return p, shares(zx, zy, observed, order, threshold, want_hits=False)[1]


def _pairs_correlation_p(
    x: np.ndarray, i: np.ndarray, j: np.ndarray, threshold: float | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """`_correlation_p` of row pairs x[i], x[j], their orderings counted together."""
    # Review finding (PR 13) shown invalid: the pair rows are gathered and standardised
    # once here, as before; `_pair_shares` standardises only the n rows the pairs use.

    def shares(
        _zx: np.ndarray,
        _zy: np.ndarray,
        observed: np.ndarray,
        order: np.ndarray,
        threshold: float | None,
        want_hits: bool = True,
    ) -> tuple[np.ndarray, np.ndarray]:
        """`_ordering_shares` over the same pairs, by `_pair_shares`."""
        return _pair_shares(x, i, j, observed, order, threshold, want_hits)

    return _correlation_p(x[i], x[j], threshold, shares)


def family_p(row: Mapping[str, Any]) -> float:
    """A pair's p in its Holm family: the paired t p, or the exact sign test p when
    every difference is equal and not zero, which leaves t undefined."""
    return float(row["p_t"] if row["p_t"] is not None else row["p_sign"])


def rasch(
    cells: Mapping[tuple[str, str], float],
    ids: Sequence[str],
    tasks: Sequence[str],
    ridge: float = 0.05,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ridge-penalised fractional Rasch fit, P = sigmoid(ability - difficulty); returns
    ability and difficulty with standard errors from the inverse penalised Hessian."""
    index = [
        (ids.index(c), tasks.index(t), min(max(v, 1e-3), 1 - 1e-3))
        for (c, t), v in cells.items()
    ]
    nc, nt = len(ids), len(tasks)

    def loss(p: np.ndarray) -> tuple[float, np.ndarray]:
        """Penalised negative log-likelihood and its gradient."""
        f, g = 0.0, np.zeros(nc + nt)
        for i, j, v in index:
            s = 1 / (1 + math.exp(-(p[i] - p[nc + j])))
            f -= v * math.log(s) + (1 - v) * math.log(1 - s)
            g[i] -= v - s
            g[nc + j] += v - s
        return f + ridge / 2 * float(p @ p), g + ridge * p

    # Ridge makes the objective strictly convex, so L-BFGS-B finds its one minimum;
    # `fit.success` goes unchecked because 120 fits on random 1-20 by 1-100 grids all
    # succeeded, and a false flag would be the line search stopping at that minimum.
    fit = optimize.minimize(loss, np.zeros(nc + nt), jac=True, method="L-BFGS-B")
    ability, difficulty = fit.x[:nc], fit.x[nc:]
    # Review finding (PR 1174, dense Hessian for thousands of tasks) does not apply: the
    # largest stored group holds 20 tasks, and no measurement calls for another method.
    hessian = ridge * np.eye(nc + nt)
    for i, j, _ in index:
        s = 1 / (1 + math.exp(-(ability[i] - difficulty[j])))
        w = s * (1 - s)
        hessian[i, i] += w
        hessian[nc + j, nc + j] += w
        hessian[i, nc + j] -= w
        hessian[nc + j, i] -= w
    se = np.sqrt(np.diag(np.linalg.inv(hessian)))
    return (
        {
            c: {
                "ability": num(ability[i]),
                "se": num(se[i]),
                "tasks": sum(1 for cell, _ in cells if cell == c),
            }
            for i, c in enumerate(ids)
        },
        {
            t: {"difficulty": num(difficulty[j]), "se": num(se[nc + j])}
            for j, t in enumerate(tasks)
        },
    )


def _by_key(values: Iterable[TrialValue]) -> dict[str, Any]:
    """key -> config -> task -> [(trial, value)], skipping unknown values."""
    out: dict[str, Any] = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for row in values:
        if row.value is not None:
            out[row.key][row.config][row.task].append((row.trial, float(row.value)))
    return out


def _pass_entry(
    rewards: Mapping[str, list[float]], tau: float, rng: np.random.Generator
) -> dict[str, Any]:
    """Pass rate at one line with its interval; pass@k and pass^k when tasks repeat."""
    n = len(rewards)
    k_min = min(len(v) for v in rewards.values())
    k_max = max(len(v) for v in rewards.values())
    p = np.array([np.mean(np.array(v) >= tau) for v in rewards.values()])
    entry: dict[str, Any] = {
        "pass1": num(p.mean()),
        "consistency": num(np.mean((2 * p - 1) ** 2)) if k_min > 1 else None,
        "mixed_share": num(np.mean((p > 0) & (p < 1))) if k_min > 1 else None,
    }
    if k_max == 1:
        hits = int(sum(v[0] >= tau for v in rewards.values()))
        ci = stats.binomtest(hits, n).proportion_ci(method="exact")
        entry.update(
            ci_low=num(ci.low),
            ci_high=num(ci.high),
            ci_method="Clopper-Pearson over tasks",
        )
    elif n > 1:
        boot = p[rng.integers(0, n, (RESAMPLES, n))].mean(1)
        entry.update(
            ci_low=num(np.percentile(boot, 2.5)),
            ci_high=num(np.percentile(boot, 97.5)),
            ci_method="bootstrap over tasks",
        )
    if k_min >= 2:
        top = min(k_min, 5)
        at, hat = {}, {}
        for k in range(1, top + 1):
            a, h = [], []
            for v in rewards.values():
                tries, hits = len(v), int(sum(s >= tau for s in v))
                a.append(1 - math.comb(tries - hits, k) / math.comb(tries, k))
                h.append(math.comb(hits, k) / math.comb(tries, k))
            at[str(k)], hat[str(k)] = float(np.mean(a)), float(np.mean(h))
        entry.update(
            pass_at_k=at,
            pass_hat_k=hat,
            k=top,
            retry_gain=num(at[str(top)] - at["1"]),
            luck=num(at["1"] - hat[str(top)]),
        )
    return entry


def _repeat_measures(
    by_key: Mapping[str, Any], config: str, rewards: Mapping[str, list[float]]
) -> dict[str, Any]:
    """Reliability across attempts of the same task: spread, ICC, resource and action
    consistency; empty when no task was attempted twice."""
    repeated = [v for v in rewards.values() if len(v) > 1]
    if not repeated:
        return {}
    rec: dict[str, Any] = {
        "run_sd": num(np.mean([np.std(v, ddof=1) for v in repeated])),
        "best_minus_mean": num(np.mean([max(v) - np.mean(v) for v in repeated])),
    }
    cvs = []
    for key in RESOURCES:
        for attempts in by_key[key][config].values():
            vals = np.array([v for _, v in attempts])
            if len(vals) > 1 and vals.mean() > 0:
                cvs.append(vals.std(ddof=1) / vals.mean())
    rec["resource_consistency"] = num(math.exp(-np.mean(cvs))) if cvs else None
    divergences = []
    for task in rewards:
        vectors: dict[str, dict[str, float]] = {}
        for key in SHARES:
            for trial, v in by_key[key][config].get(task, []):
                vectors.setdefault(trial, {})[key] = v
        full = [np.array([d.get(k, 0.0) for k in SHARES]) for d in vectors.values()]
        full = [f for f in full if f.sum() > 0]
        divergences += [
            jensenshannon(a, b, base=2) ** 2 for a, b in combinations(full, 2)
        ]
    rec["action_consistency"] = num(1 - np.mean(divergences)) if divergences else None
    groups = [np.array(v) for v in rewards.values()]
    total, k = sum(len(g) for g in groups), len(groups)
    if total > k > 1:
        grand = np.concatenate(groups).mean()
        msb = sum(len(g) * (g.mean() - grand) ** 2 for g in groups) / (k - 1)
        msw = sum(((g - g.mean()) ** 2).sum() for g in groups) / (total - k)
        n0 = (total - sum(len(g) ** 2 for g in groups) / total) / (k - 1)
        icc = (msb - msw) / (msb + (n0 - 1) * msw) if msb + (n0 - 1) * msw > 0 else None
        rec["icc"] = num(icc)
        if icc is not None:
            # A negative ICC means no clustering, so the design effect floors it at 0;
            # unfloored, uneven repeats can drive a task's effective attempts below 0.
            rho = max(icc, 0.0)
            rec["effective_attempts"] = num(
                np.mean([len(g) / (1 + (len(g) - 1) * rho) for g in groups])
            )
    return rec


def _config_record(
    by_key: Mapping[str, Any], config: str, rng: np.random.Generator
) -> dict[str, Any] | None:
    """Mean, intervals, pass rates and reliability of one configuration over tasks."""
    # The charts' 95% t interval is stored per metric on each summary row
    # (`mean_interval` in analyze_stats); this record keeps `se` and the bootstrap.
    rewards = {t: [v for _, v in vs] for t, vs in by_key["reward"][config].items()}
    if not rewards:
        return None
    x = np.array([np.mean(v) for v in rewards.values()])
    n = len(x)
    rec: dict[str, Any] = {
        "n": n,
        "k_min": min(len(v) for v in rewards.values()),
        "k_max": max(len(v) for v in rewards.values()),
        "mean": num(x.mean()),
        "se": num(x.std(ddof=1) / math.sqrt(n)) if n > 1 else None,
    }
    if n > 1:
        boot = x[rng.integers(0, n, (RESAMPLES, n))].mean(1)
        rec["boot_low"] = num(np.percentile(boot, 2.5))
        rec["boot_high"] = num(np.percentile(boot, 97.5))
    rec["pass"] = {str(tau): _pass_entry(rewards, tau, rng) for tau in PASS_TAUS}
    rec["stable_share"] = num(np.mean(x >= STABLE_SOLVE)) if rec["k_min"] > 1 else None
    rec.update(_repeat_measures(by_key, config, rewards))
    every = np.sort(np.concatenate([np.array(v) for v in rewards.values()]))
    tail = every[: max(1, math.ceil(0.2 * len(every)))]
    rec["cvar20"] = num(tail.mean())
    # A tail of one value says nothing about how bad the bad runs are.
    rec["cvar20_flat"] = bool(tail.max() - tail.min() < FLAT)
    rec["cover"] = {str(t): num(np.mean(x >= t)) for t in COVER_TAUS}
    return rec


def pair(
    a: str, b: str, means: Mapping[str, Mapping[str, float]]
) -> dict[str, Any] | None:
    """Paired tests of a over b on their shared tasks; None below two shared tasks."""
    shared = sorted(set(means[a]) & set(means[b]))
    n = len(shared)
    if n < 2:
        return None
    d = np.array([means[a][t] - means[b][t] for t in shared])
    sd = d.std(ddof=1)
    row: dict[str, Any] = {"a": a, "b": b, "n": n, "delta": num(d.mean())}
    if sd > FLAT:
        row["p_t"] = num(2 * stats.t.sf(abs(d.mean() / (sd / math.sqrt(n))), n - 1))
    else:
        # Equal differences (0.6 - 0.4 and 0.4 - 0.2 among them) leave t undefined.
        row["p_t"] = 1.0 if abs(d.mean()) <= FLAT else None
    row["p_wilcoxon"] = (
        num(stats.wilcoxon(d).pvalue) if n >= 5 and np.any(d != 0) else None
    )
    wins, losses = int((d > 0).sum()), int((d < 0).sum())
    row["wins"], row["losses"] = wins, losses
    row["p_sign"] = (
        num(stats.binomtest(wins, wins + losses, 0.5).pvalue) if wins + losses else 1.0
    )
    pa = np.array([means[a][t] >= 0.5 for t in shared])
    pb = np.array([means[b][t] >= 0.5 for t in shared])
    only_a, only_b = int((pa & ~pb).sum()), int((~pa & pb).sum())
    row.update(
        mcnemar_a_only=only_a,
        mcnemar_b_only=only_b,
        p_mcnemar=num(stats.binomtest(only_a, only_a + only_b, 0.5).pvalue)
        if only_a + only_b
        else 1.0,
    )
    # Paired t, not a percentile bootstrap: the bootstrap covers 71-82% at 3-5 tasks.
    row["ci_low"], row["ci_high"] = mean_interval(d.mean(), sd, n)
    se, quantile = sd / math.sqrt(n), stats.t.ppf(0.975, n - 1)
    row["mde"] = num((quantile + stats.t.ppf(POWER, n - 1)) * se)
    base = np.mean([means[b][t] for t in shared])
    row["normalized_gain"] = num(d.mean() / (1 - base)) if base < 1 else None
    return row


def compared_set(
    coverage: Mapping[str, Collection[str]], complete: Sequence[str]
) -> tuple[list[str], list[str]]:
    """The compared configurations and shared tasks: three or more complete ones, else
    the leading ones by tasks covered whose count x shared tasks is largest."""

    def shared(keys: Sequence[str]) -> list[str]:
        """The tasks every configuration in *keys* has a reward on."""
        sets = [set(coverage.get(k, ())) for k in keys]
        return sorted(set.intersection(*sets)) if sets else []

    if len(complete) >= 3:
        return list(complete), shared(complete)
    order = sorted(coverage, key=lambda c: (-len(coverage[c]), c))
    best: list[str] = []
    common: set[str] = set()
    score = 0
    for size, key in enumerate(order, 1):
        common = set(coverage[key]) if size == 1 else common & set(coverage[key])
        # A tie keeps the smaller set, on more shared tasks.
        if size >= 3 and len(common) >= 2 and size * len(common) > score:
            best, score = order[:size], size * len(common)
    # Review finding (cap the set, as correlation grows with shared tasks squared) does
    # not hold on measured data: the largest stored board has 256 tasks, RandomBench's
    # 224 shared store a 474 KB matrix, and complete boards store the same (2026-11-02).
    return (best, shared(best)) if best else (list(complete), shared(complete))


def _field(
    compared: Sequence[str],
    shared: Sequence[str],
    means: Mapping[str, Mapping[str, float]],
    lookup: Mapping[tuple[str, str], dict[str, Any]],
    holm_family: int,
    rng: np.random.Generator,
) -> dict[str, Any]:
    """Omnibus tests, bootstrap rank intervals and Holm tiers over the compared
    configurations on the tasks they all ran."""
    # Ranks and tiers start at three compared configurations; for two, their row in
    # `pairs` already holds the gap, its t interval and p.
    if len(compared) < 3 or len(shared) < 2:
        return {"omnibus": None, "ranks": {}, "tiers": {}}
    x = np.array([[means[c][t] for c in compared] for t in shared])
    n, k = x.shape
    friedman = stats.friedmanchisquare(*x.T)
    grand = x.mean()
    ssm = n * ((x.mean(0) - grand) ** 2).sum()
    sst = k * ((x.mean(1) - grand) ** 2).sum()
    sse = ((x - grand) ** 2).sum() - ssm - sst
    dfm, dfe = k - 1, (n - 1) * (k - 1)
    f = (ssm / dfm) / (sse / dfe) if sse > 0 else None
    omnibus = {
        "configs": k,
        "tasks": n,
        "friedman_chi2": num(friedman.statistic),
        "friedman_df": k - 1,
        "friedman_p": num(friedman.pvalue),
        "kendall_w": num(friedman.statistic / (n * (k - 1))),
        "anova_f": num(f),
        "anova_df": [dfm, dfe],
        "anova_p": num(stats.f.sf(f, dfm, dfe)) if f is not None else None,
        "holm_family": holm_family,
    }
    # One array draw gives the stream that one draw per resample gave. Review finding
    # (PR 13) shown invalid: `_config_record` and `pair` already draw (RESAMPLES, n) at
    # once, so this array is no larger than theirs.
    picks = rng.integers(0, n, (RESAMPLES, n))
    draws, step = np.empty((RESAMPLES, k)), max(1, 2_000_000 // (n * k))
    for lo in range(0, RESAMPLES, step):
        boot = x[picks[lo : lo + step]].mean(1)
        draws[lo : lo + step] = stats.rankdata(-boot, axis=1, method="min")
    point = stats.rankdata(-x.mean(0), method="min")
    ranks = {
        c: {
            "low": num(np.percentile(draws[:, j], 2.5)),
            "median": num(np.percentile(draws[:, j], 50)),
            "high": num(np.percentile(draws[:, j], 97.5)),
            "p_first": num(np.mean(draws[:, j] == 1)),
            "point": int(point[j]),
        }
        for j, c in enumerate(compared)
    }
    tiers: dict[str, int] = {}
    leader, tier = None, 0
    for c in sorted(compared, key=lambda c: -float(x[:, compared.index(c)].mean())):
        if leader is None or lookup[(leader, c)].get("p_holm", 1.0) < 0.05:
            leader, tier = c, tier + 1
        tiers[c] = tier
    return {"omnibus": omnibus, "ranks": ranks, "tiers": tiers}


def _task_quality(
    compared: Sequence[str],
    shared: Sequence[str],
    means: Mapping[str, Mapping[str, float]],
    rewards: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Per-task discrimination, spread, noise and saturation, task-by-task correlation
    and its duplicate marks, over the compared configurations."""
    if len(compared) < 3 or len(shared) < 2:
        return [], [], None
    x = np.array([[means[c][t] for c in compared] for t in shared])
    k = len(compared)
    tasks = []
    for j, t in enumerate(shared):
        rest = np.delete(x, j, axis=0).mean(0)
        spread = float(x[j].std(ddof=1))
        mean = float(x[j].mean())
        saturated = bool(
            mean >= SATURATED_HIGH or mean <= SATURATED_LOW or spread < SATURATED_SPREAD
        )
        # A correlation over equal scores is undefined, and a saturated row's is noise.
        varies = x[j].std() > FLAT and rest.std() > FLAT and not saturated
        disc = np.corrcoef(x[j], rest)[0, 1] if varies else None
        within = [
            np.std([v for _, v in rewards[c][t]], ddof=1)
            for c in compared
            if len(rewards[c].get(t, [])) > 1
        ]
        noise = float(np.mean(within)) if within else None
        tasks.append(
            {
                "task": t,
                "field_mean": num(mean),
                "spread": num(spread),
                "discrimination": num(disc),
                "repeat_sd": num(noise),
                "snr": num(spread / noise) if noise else None,
                "saturated": saturated,
            }
        )
    scored = [i for i, row in enumerate(tasks) if row["discrimination"] is not None]
    rests = np.array([np.delete(x, i, axis=0).mean(0) for i in scored]).reshape(-1, k)
    p_disc, _ = _correlation_p(x[scored].reshape(-1, k), rests)
    adjusted = benjamini_hochberg(p_disc.tolist())
    for i, q in zip(scored, adjusted, strict=True):
        tasks[i]["discrimination_significant"] = bool(q < ALPHA)
    # A task every configuration scored alike has no correlation; `num` stores None.
    with np.errstate(invalid="ignore", divide="ignore"):
        corr = np.corrcoef(x)
    return tasks, _correlation_rows(shared, corr), _duplicate_marks(shared, x, corr)


def _correlation_rows(shared: Sequence[str], corr: np.ndarray) -> Plain:
    """Each task pair's r as stored: a Python float, none for NaN or infinity, so the
    list holds nothing `clean` would change."""
    held = corr.astype(object)
    held[~np.isfinite(corr)] = None
    return Plain(
        {"a": a, "b": b, "r": r}
        for a, row in zip(shared, held.tolist(), strict=True)
        for b, r in zip(shared, row, strict=True)
    )


def _duplicate_marks(
    shared: Sequence[str], x: np.ndarray, corr: np.ndarray
) -> dict[str, Any]:
    """Task pairs at DUPLICATE_R or more that hold for this many run groups after
    Benjamini-Hochberg over every defined pair, and how many such pairs chance gives."""
    k = x.shape[1]
    vary = x.std(axis=1) > FLAT
    i, j = np.triu_indices(len(shared), 1)
    keep = vary[i] & vary[j] & np.isfinite(corr[i, j])
    i, j, r = i[keep], j[keep], corr[i, j][keep]
    # Review finding shown invalid (PR 1437, unbounded work): 254 tasks of seven groups,
    # the most the exact path takes, cost 1.07 s on a worker thread; the largest stored
    # board (254 tasks, five groups) costs 0.03 s, so no cap is set (2026-11-03).
    p, reach = _pairs_correlation_p(x, i, j, DUPLICATE_R)
    q = np.asarray(benjamini_hochberg(p.tolist()))
    high = r >= DUPLICATE_R
    return {
        "threshold": DUPLICATE_R,
        "groups": k,
        "pairs": int(len(r)),
        "chance": num(float(reach.sum())),
        "marks": [
            [shared[a], shared[b]]
            for a, b in zip(i[high & (q < ALPHA)], j[high & (q < ALPHA)], strict=True)
        ],
    }


#: The trial's length, which every run records; length bias is reward's rank
#: correlation with it.
LENGTH_KEY = "output_tokens"


def _cell_means(
    values: Iterable[TrialValue],
) -> dict[str, dict[tuple[str, str], float]]:
    """key -> (configuration, case) -> mean over that cell's trials."""
    sums: dict[str, dict[tuple[str, str], list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for row in values:
        if row.value is not None:
            sums[row.key][(row.config, row.task)].append(float(row.value))
    return {
        key: {cell: float(np.mean(v)) for cell, v in cells.items()}
        for key, cells in sums.items()
    }


def _agreement(xs: Sequence[float], ys: Sequence[float]) -> dict[str, Any]:
    """Pearson, Spearman and Kendall between two paired series, with Kendall's p."""
    tau = stats.kendalltau(xs, ys)
    return {
        "n": len(xs),
        "pearson": num(stats.pearsonr(xs, ys)[0]),
        "spearman": num(stats.spearmanr(xs, ys)[0]),
        "kendall": num(tau[0]),
        "kendall_p": num(tau[1]),
        "mean_abs_gap": num(np.mean(np.abs(np.array(ys) - np.array(xs)))),
    }


def length_bias(
    values: Iterable[TrialValue], judged: Container[str] | None = None
) -> dict[str, Any] | None:
    """Within-task rank correlation of output tokens with reward over the *judged*
    trials (all when None), p clustered by task; none below five ranked trials."""
    by_trial: dict[str, dict[str, Any]] = defaultdict(dict)
    for row in values:
        if judged is not None and row.trial not in judged:
            continue
        if row.value is not None and row.key in ("reward", LENGTH_KEY):
            by_trial[row.trial][row.key] = float(row.value)
            by_trial[row.trial] |= {"task": row.task, "config": row.config}
    points = [
        (d["task"], d[LENGTH_KEY], d["reward"], d["config"])
        for d in by_trial.values()
        if "reward" in d and LENGTH_KEY in d
    ]
    if len(points) < 5:
        return None
    by_task: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for task, tokens, reward, _config in points:
        by_task[task].append((tokens, reward))
    # Tokens and rewards ranked inside each task, so a hard task's long runs and low
    # scores do not read as length being rewarded or punished.
    groups = []
    for rows in by_task.values():
        centre = (len(rows) + 1) / 2
        tokens, reward = np.array(rows).T
        groups.append(
            (stats.rankdata(tokens) - centre, stats.rankdata(reward) - centre)
        )
    x = np.concatenate([g[0] for g in groups])
    y = np.concatenate([g[1] for g in groups])
    clusters = [g for g in groups if (g[0] ** 2).sum() > 0]
    sxx = float((x**2).sum())
    ranked = sum(len(gx) for gx, _ in clusters)
    if len(clusters) < 2 or ranked < 5 or sxx == 0 or y.std() == 0:
        return None
    beta = float((x * y).sum()) / sxx
    scores = [float((gx * (gy - beta * gx)).sum()) for gx, gy in clusters]
    g = len(clusters)
    se = math.sqrt(g / (g - 1) * sum(sc**2 for sc in scores)) / sxx
    # Review finding (PR 1437, no p when every task agrees) left as is: se is 0 only
    # when every ranked task orders its rewards exactly by length, a fit the
    # clustered test cannot score, so the card shows p unavailable, not a wrong p.
    p = float(2 * stats.t.sf(abs(beta / se), g - 1)) if se > 0 else None
    # Tasks whose trials share one length carry no ranks, so rho is taken over the rest.
    cx = np.concatenate([gx for gx, _ in clusters])
    cy = np.concatenate([gy for _, gy in clusters])
    return {
        "rho": num(np.corrcoef(cx, cy)[0, 1]) if cy.std() > 0 else None,
        "p": num(p),
        "n": ranked,
        "tasks": g,
        # Review finding (PR 1437, plot only ranked tasks) left as is: the scatter is
        # raw tokens against raw reward, never the within-task ranks rho uses, so it
        # shows every trial and the label states the sample.
        "points": [[num(t), num(r), c] for _, t, r, c in points],
    }


def judge_agreement(values: Sequence[TrialValue]) -> dict[str, Any]:
    """How every two graders agree on the cases they share: values carry `config` as
    the row (run group) id, `task` as the case and `key` as the grader's name."""
    cells = _cell_means(values)
    pairs = []
    for a, b in combinations(sorted(cells), 2):
        shared = sorted(set(cells[a]) & set(cells[b]))
        if not shared:
            continue
        cx, cy = [cells[a][c] for c in shared], [cells[b][c] for c in shared]
        per_config: dict[str, tuple[list[float], list[float]]] = defaultdict(
            lambda: ([], [])
        )
        for (config, _case), x, y in zip(shared, cx, cy, strict=True):
            per_config[config][0].append(x)
            per_config[config][1].append(y)
        xs = [float(np.mean(v[0])) for v in per_config.values()]
        ys = [float(np.mean(v[1])) for v in per_config.values()]
        pairs.append(
            {
                "a": a,
                "b": b,
                "configs": [
                    {"config": config, "a": num(x), "b": num(y)}
                    for config, x, y in sorted(zip(per_config, xs, ys, strict=True))
                ],
                "cases": [[num(x), num(y)] for x, y in zip(cx, cy, strict=True)],
                "config_level": _agreement(xs, ys) if len(xs) >= 3 else None,
                "case_level": _agreement(cx, cy) if len(cx) >= 5 else None,
            }
        )
    return clean({"pairs": pairs})


def group_statistics(
    values: Iterable[TrialValue],
    ids: Sequence[str],
    compared: Sequence[str],
    judged: Container[str] | None = None,
) -> dict[str, Any]:
    """Every inferential statistic for one group, as rows keyed by configuration, pair
    or task; `compared` names the configurations the field compares (`compared_set`),
    and `judged` the trials a judge graded, which length bias reads."""
    rng = np.random.default_rng(SEED)
    values = list(values)
    by_key = _by_key(values)
    means = {
        c: {
            t: float(np.mean([v for _, v in vs]))
            for t, vs in by_key["reward"][c].items()
        }
        for c in ids
    }
    per_config = {
        c: rec for c in ids if (rec := _config_record(by_key, c, rng)) is not None
    }
    members = [c for c in ids if c in compared and c in per_config]
    # Review finding (pass the set's tasks in with it as one value) changes no result:
    # `compared_set` and this read the same reward values, so both find the members'
    # common tasks.
    shared = (
        sorted(set.intersection(*[set(means[c]) for c in members])) if members else []
    )
    # A pair inside the compared set is tested on its shared tasks, so Holm, the tiers
    # and the ranks read one sample; any other pair keeps every task the two share.
    on_shared = {c: {t: means[c][t] for t in shared} for c in members}
    pairs = [
        row
        for a in ids
        for b in ids
        if a != b
        and means[a]
        and means[b]
        and (row := pair(a, b, on_shared if {a, b} <= on_shared.keys() else means))
    ]
    lookup = {(r["a"], r["b"]): r for r in pairs}
    family = [p for p in combinations(members, 2) if p in lookup]
    adjusted_p = holm([family_p(lookup[p]) for p in family])
    for (a, b), adjusted in zip(family, adjusted_p, strict=True):
        lookup[(a, b)]["p_holm"] = adjusted
        lookup[(b, a)]["p_holm"] = adjusted
    field = _field(members, shared, means, lookup, len(family), rng)
    tasks, task_corr, marks = _task_quality(members, shared, means, by_key["reward"])
    rated = [c for c in ids if means[c]]
    ability, difficulty = (
        rasch(
            {(c, t): v for c in rated for t, v in means[c].items()},
            rated,
            sorted({t for c in rated for t in means[c]}),
        )
        if rated
        else ({}, {})
    )
    return clean(
        {
            "config": per_config,
            "pairs": pairs,
            "omnibus": field["omnibus"],
            "ranks": field["ranks"],
            "tiers": field["tiers"],
            "tasks": tasks,
            "task_corr": task_corr,
            "task_corr_marks": marks,
            "irt_ability": ability,
            "irt_difficulty": difficulty,
            "length_bias": length_bias(values, judged),
            "pass_taus": PASS_TAUS,
            "cover_taus": COVER_TAUS,
            "stable_solve": STABLE_SOLVE,
            "power": {"alpha": 0.05, "power": POWER, "test": "paired t"},
        }
    )
