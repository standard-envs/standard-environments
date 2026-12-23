"""Inferential statistics for one Analyze group, from its stored per-trial values; pure
functions over rows, so the caller owns reading and storing them."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from decimal import Decimal
from itertools import combinations, permutations
from typing import Any, NamedTuple

import numpy as np
from scipy import optimize, special, stats

#: Fixed seed, so a recomputation of unchanged rows stores identical intervals.
SEED = 20261023
#: Bootstrap resamples for every interval and rank distribution.
RESAMPLES = 4000
#: Pass lines a fractional reward is cut at; 0.5 is the board's default.
PASS_TAUS = (0.3, 0.5, 0.7)
#: The share-of-tasks curve's x axis: every 0.05 from 0 to 1.
COVER_TAUS = tuple(round(x, 2) for x in np.arange(0.0, 1.0001, 0.05))
#: A task is saturated when the field's mean sits at either end or barely differs.
SATURATED_HIGH, SATURATED_LOW, SATURATED_SPREAD = 0.9, 0.1, 0.05
#: Spread under which scores count as equal; a correlation over them is undefined.
FLAT = 1e-9
#: Significance level of each per-task correlation test, after Benjamini-Hochberg.
ALPHA = 0.05
#: Most orderings a correlation test counts exactly: all 5,040 of seven groups (330
#: tasks in 0.013 s, 2026-11-30). More groups take the t test, held to the tie floor.
EXACT_ORDERINGS = 5040
#: Power the smallest detectable gap is stated at, for a two-sided 5% paired t test.
POWER = 0.80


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


def clean(value: Any) -> Any:
    """Recursively turn NaN, infinities, decimals and numpy scalars into JSON values."""
    if isinstance(value, Mapping):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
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


def reaches(values: Any, line: float) -> Any:
    """Whether each value is at or above *line*, one within `FLAT` under it included."""
    return np.asarray(values) >= line - FLAT


def levels(rows: np.ndarray) -> np.ndarray:
    """Each row's values as whole levels from 0 up, sorted neighbours within `FLAT` on
    one level, so a rank over them reads a rounding difference as a tie."""
    # Reviews (STA-1513) do not hold: no NaN can tie with the top value, as ingest
    # refuses one (`reward_dimensions.py`); and no chain of near values joins scores
    # `FLAT` apart: in 14 boards' 33,008 saved rewards the widest level is 3.85e-10,
    # and measuring from a level's first value gives the same levels (2026-12-23).
    order = np.argsort(rows, axis=1)
    steps = np.diff(np.take_along_axis(rows, order, axis=1), axis=1) > FLAT
    out = np.zeros(rows.shape, dtype=int)
    np.put_along_axis(out, order[:, 1:], np.cumsum(steps, axis=1), axis=1)
    return out


def _tie_floor(rows: np.ndarray) -> np.ndarray:
    """Per row, the smallest two-sided p an ordering test gives it: the orderings that
    keep it, twice over when it is symmetric and an ordering reflects it (r = -1)."""
    k = rows.shape[1]
    ordered = np.sort(rows, axis=1)
    slot = np.arange(len(rows))[:, None] * k + levels(rows)
    counts = np.bincount(slot.ravel(), minlength=rows.size).reshape(rows.shape)
    kept = np.exp(special.gammaln(counts + 1).sum(axis=1) - special.gammaln(k + 1))
    centre = ordered.mean(axis=1, keepdims=True)
    mirrored = np.all(np.abs(ordered + ordered[:, ::-1] - 2 * centre) <= FLAT, axis=1)
    return np.minimum(1.0, kept * np.where(mirrored, 2, 1))


def _ordering_shares(
    zx: np.ndarray, zy: np.ndarray, observed: np.ndarray, order: np.ndarray
) -> np.ndarray:
    """Per row, the share of *order*'s orderings of `zy` whose |r| reaches the observed
    |r|."""
    k = zx.shape[1]
    hits = np.zeros(len(zx))
    step = max(1, 2_000_000 // (len(order) * k))
    for lo in range(0, len(zx), step):
        r = np.einsum("pk,pok->po", zx[lo : lo + step], zy[lo : lo + step][:, order])
        hits[lo : lo + step] = (
            np.abs(r) >= np.abs(observed[lo : lo + step, None]) - 1e-12
        ).sum(1)
    return hits / len(order)


def _correlation_p(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Two-sided p of Pearson r between matched rows of `x` and `y` (rows by groups)."""
    k = x.shape[1]
    zx, zy = _standard(x), _standard(y)
    observed = np.einsum("pk,pk->p", zx, zy)
    if math.factorial(k) <= EXACT_ORDERINGS:
        # Every ordering, counted exactly: a t test reads two five-group rows scored
        # 1, 1, 0, 0, 0 alike as p = 0, where 12 of the 120 orderings give them.
        order = np.array(list(permutations(range(k))))
        return _ordering_shares(zx, zy, observed, order)
    # The t test gives p = 0 for two 14-group rows only one group solved (r = 1);
    # the orderings give 1/14, so t is held to that tie floor. Review finding (PR 1437):
    # on the 8-to-17-group stored boards, t sits within 26% of a 100,000-ordering tail,
    # moving three tasks across Benjamini-Hochberg's line both ways (2026-11-03).
    return np.maximum(_r_pvalue(observed, k), np.maximum(_tie_floor(x), _tie_floor(y)))


def family_p(row: Mapping[str, Any]) -> float:
    """A pair's p in its Holm family: the paired t p, or the exact sign test p when
    every difference is equal and not zero, which leaves t undefined."""
    return float(row["p_t"] if row["p_t"] is not None else row["p_sign"])


def paired_p(delta: float, sd: float, n: int) -> float | None:
    """The paired t p of a mean difference. Equal differences (0.6 - 0.4 and 0.4 - 0.2
    among them) leave t undefined: 1 when they are zero, else None."""
    if sd > FLAT:
        return num(2 * stats.t.sf(abs(delta / (sd / math.sqrt(n))), n - 1))
    return 1.0 if abs(delta) <= FLAT else None


def gap_error(mde: float, n: int) -> float:
    """The standard error of a paired gap, taken back from its 95% detectable gap."""
    return mde / float(stats.t.ppf(0.975, n - 1) + stats.t.ppf(POWER, n - 1))


def match_holm(row: dict[str, Any], family: int) -> None:
    """Restate a pair's interval and detectable gap at the level its Holm p was judged
    at, so the interval excludes zero exactly when that p is under 0.05."""
    if row["p_t"] is None:
        # Equal differences are judged by the sign test and have no t interval.
        row["ci_low"] = row["ci_high"] = row["mde"] = None
        return
    if "p_holm" not in row:
        # Outside the family, a pair keeps its 95% interval beside its raw p.
        return
    # The final adjusted p, not the pair's rank: an earlier pair can hold it back. A raw
    # p of 0 takes the family's largest multiplier; one read back above its Holm p, 1.
    # Review (PR 4294), shown invalid: no earlier pair holds a 0 back, since `holm`
    # sorts by p and only other zeros come before it, so its own p_holm is 0.
    factor = max(row["p_holm"] / row["p_t"], 1.0) if row["p_t"] > 0 else family
    df = row["n"] - 1
    power = float(stats.t.ppf(POWER, df))
    se = gap_error(row["mde"], row["n"])
    quantile = float(stats.t.isf(0.025 / factor, df))
    row["ci_low"] = num(row["delta"] - quantile * se)
    row["ci_high"] = num(row["delta"] + quantile * se)
    row["mde"] = num((quantile + power) * se)


def rasch(
    cells: Mapping[tuple[str, str], float],
    ids: Sequence[str],
    tasks: Sequence[str],
    ridge: float = 0.05,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ridge-penalised fractional Rasch fit, P = sigmoid(ability - difficulty): each
    ability with its error against the groups' average, each difficulty with its own."""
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
    covariance = np.linalg.inv(hessian)
    difficulty_se = np.sqrt(np.diag(covariance)[nc:])
    # An ability's own error holds the scale's zero point, which every group shares; its
    # distance from the average drops it. One group has no average to differ from.
    centre = np.eye(nc) - 1 / nc
    apart = np.sqrt(np.diag(centre @ covariance[:nc, :nc] @ centre))
    return (
        {
            c: {
                "ability": num(ability[i]),
                "se": num(apart[i]) if nc > 1 else None,
                "tasks": sum(1 for cell, _ in cells if cell == c),
            }
            for i, c in enumerate(ids)
        },
        {
            t: {"difficulty": num(difficulty[j]), "se": num(difficulty_se[j])}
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
    p = np.array([np.mean(reaches(v, tau)) for v in rewards.values()])
    entry: dict[str, Any] = {"pass1": num(p.mean())}
    if k_max == 1:
        hits = int(sum(reaches(v[0], tau) for v in rewards.values()))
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
                tries, hits = len(v), int(reaches(v, tau).sum())
                a.append(1 - math.comb(tries - hits, k) / math.comb(tries, k))
                h.append(math.comb(hits, k) / math.comb(tries, k))
            at[str(k)], hat[str(k)] = float(np.mean(a)), float(np.mean(h))
        entry.update(pass_at_k=at, pass_hat_k=hat, k=top)
    return entry


def _config_record(
    by_key: Mapping[str, Any], config: str, rng: np.random.Generator
) -> dict[str, Any] | None:
    """Mean, intervals, pass rates and coverage of one configuration over tasks."""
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
    rec["cover"] = {str(t): num(np.mean(reaches(x, t))) for t in COVER_TAUS}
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
    row["p_t"] = paired_p(d.mean(), sd, n)
    wins, losses = int((d > FLAT).sum()), int((d < -FLAT).sum())
    row["wins"], row["losses"] = wins, losses
    row["p_sign"] = (
        num(stats.binomtest(wins, wins + losses, 0.5).pvalue) if wins + losses else 1.0
    )
    # Paired t, not a percentile bootstrap: the bootstrap covers 71-82% at 3-5 tasks.
    row["ci_low"], row["ci_high"] = mean_interval(d.mean(), sd, n)
    se, quantile = sd / math.sqrt(n), stats.t.ppf(0.975, n - 1)
    row["mde"] = num((quantile + stats.t.ppf(POWER, n - 1)) * se)
    return row


def compared_set(
    coverage: Mapping[str, Collection[str]], complete: Sequence[str]
) -> tuple[list[str], list[str]]:
    """The complete configurations and the tasks every one of them has a reward on;
    incomplete configurations never substitute for missing complete ones (STA-867)."""
    sets = [set(coverage.get(k, ())) for k in complete]
    return list(complete), (sorted(set.intersection(*sets)) if sets else [])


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
    friedman = stats.friedmanchisquare(*levels(x).T)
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
        draws[lo : lo + step] = stats.rankdata(-levels(boot), axis=1, method="min")
    point = stats.rankdata(-levels(x.mean(0)[None])[0], method="min")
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
    for c in sorted(compared, key=lambda c: int(point[compared.index(c)])):
        if leader is None or lookup[(leader, c)].get("p_holm", 1.0) < 0.05:
            leader, tier = c, tier + 1
        tiers[c] = tier
    return {"omnibus": omnibus, "ranks": ranks, "tiers": tiers}


def _task_quality(
    compared: Sequence[str],
    shared: Sequence[str],
    means: Mapping[str, Mapping[str, float]],
    rewards: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Per-task discrimination, spread, noise and saturation over the compared
    configurations."""
    if len(compared) < 3 or len(shared) < 2:
        return []
    x = np.array([[means[c][t] for c in compared] for t in shared])
    k = len(compared)
    tasks = []
    for j, t in enumerate(shared):
        rest = np.delete(x, j, axis=0).mean(0)
        spread = float(x[j].std(ddof=1))
        mean = float(x[j].mean())
        saturated = bool(
            reaches(mean, SATURATED_HIGH)
            or mean <= SATURATED_LOW + FLAT
            or not reaches(spread, SATURATED_SPREAD)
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
                "snr": num(spread / noise) if noise and noise > FLAT else None,
                "saturated": saturated,
            }
        )
    scored = [i for i, row in enumerate(tasks) if row["discrimination"] is not None]
    rests = np.array([np.delete(x, i, axis=0).mean(0) for i in scored]).reshape(-1, k)
    p_disc = _correlation_p(x[scored].reshape(-1, k), rests)
    adjusted = benjamini_hochberg(p_disc.tolist())
    for i, q in zip(scored, adjusted, strict=True):
        tasks[i]["discrimination_significant"] = bool(q < ALPHA)
    return tasks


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
    ranked = levels(np.array([xs, ys]))
    tau = stats.kendalltau(*ranked)
    return {
        "n": len(xs),
        "pearson": num(stats.pearsonr(xs, ys)[0]),
        "spearman": num(stats.spearmanr(*ranked)[0]),
        "kendall": num(tau[0]),
        "kendall_p": num(tau[1]),
        "mean_abs_gap": num(np.mean(np.abs(np.array(ys) - np.array(xs)))),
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
) -> dict[str, Any]:
    """Every inferential statistic for one group, as rows keyed by configuration, pair
    or task; `compared` names the configurations the field compares (`compared_set`)."""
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
    for row in pairs:
        match_holm(row, len(family))
    field = _field(members, shared, means, lookup, len(family), rng)
    tasks = _task_quality(members, shared, means, by_key["reward"])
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
            "irt_ability": ability,
            "irt_difficulty": difficulty,
            "pass_taus": PASS_TAUS,
            "cover_taus": COVER_TAUS,
            "power": {"alpha": 0.05, "power": POWER, "test": "paired t"},
        }
    )
