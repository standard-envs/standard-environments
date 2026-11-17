"""Deterministic inputs for `group_statistics`, seeded by Python's `random` (a fixed
stream), so outputs recorded once hold across numpy releases."""

import random
from collections.abc import Callable, Sequence
from typing import NamedTuple

from ge_api.services.analyze_statistics import RESOURCES, SHARES, TrialValue

#: One 'org/name' task key per index, as the board stores them.
TASK = "org/t{:03d}".format


class Fixture(NamedTuple):
    """The four arguments `group_statistics` takes."""

    values: list[TrialValue]
    ids: list[str]
    compared: list[str]
    judged: set[str]


def _ids(count: int) -> list[str]:
    """Run group ids the way boards key them: `c` and eight hex digits."""
    return [f"c{i:08x}" for i in range(count)]


def _grid(rng: random.Random, configs: int, tasks: int) -> list[list[float]]:
    """Rewards on a 0.01 grid: skill less difficulty plus noise, clipped to 0 and 1."""
    skill = [
        0.25 + 0.6 * i / max(1, configs - 1) + 0.1 * rng.random()
        for i in range(configs)
    ]
    hard = [rng.random() for _ in range(tasks)]
    return [
        [
            min(
                1.0,
                max(0.0, round(s - 0.55 * h + 0.45 + 0.3 * (rng.random() - 0.5), 2)),
            )
            for h in hard
        ]
        for s in skill
    ]


def _rows(
    rng: random.Random,
    ids: list[str],
    grid: Sequence[Sequence[float | None]],
    attempts: int = 1,
    extras: bool = False,
) -> list[TrialValue]:
    """Trial values for every cell of *grid* that is not None, a row per attempt; with
    *extras*, the resources, tool shares and output tokens a repeated run records."""
    values = []
    for config, row in zip(ids, grid, strict=True):
        for index, score in enumerate(row):
            if score is None:
                continue
            for attempt in range(attempts):
                task, trial = TASK(index), f"{config}-{index}-{attempt}"
                jitter = 0.0 if attempts == 1 else 0.2 * (rng.random() - 0.5)
                reward = min(1.0, max(0.0, round(score + jitter, 2)))
                values.append(TrialValue(config, task, "reward", reward, trial))
                if not extras:
                    continue
                shares = [rng.random() for _ in SHARES]
                columns = {
                    RESOURCES[0]: 0.1 + rng.random(),
                    RESOURCES[1]: 60 + 100 * rng.random(),
                    RESOURCES[2]: float(int(5 + 30 * rng.random())),
                    "output_tokens": float(int(1000 + 4000 * rng.random())),
                    **{k: s / sum(shares) for k, s in zip(SHARES, shares, strict=True)},
                }
                values += [
                    TrialValue(config, task, k, v, trial) for k, v in columns.items()
                ]
    return values


def _grid_fixture(seed: int, configs: int, tasks: int) -> Fixture:
    """One attempt per task over *configs* groups, all of them compared."""
    rng, ids = random.Random(seed), _ids(configs)
    return Fixture(_rows(rng, ids, _grid(rng, configs, tasks)), ids, ids, set())


def _repeated() -> Fixture:
    """Three attempts of every task with the extra measures, half the trials judged."""
    rng, ids = random.Random(4), _ids(6)
    values = _rows(rng, ids, _grid(rng, 6, 40), attempts=3, extras=True)
    return Fixture(values, ids, ids, {v.trial for v in values if hash_parity(v.trial)})


def hash_parity(trial: str) -> bool:
    """A fixed half of the trials: ids whose character codes sum to an even number."""
    return sum(map(ord, trial)) % 2 == 0


def _edges() -> Fixture:
    """A constant task, a saturated and a zero task, two identical task columns, a task
    only one group ran, and a group that skipped four tasks."""
    rng, ids = random.Random(6), _ids(6)
    grid: list[list[float | None]] = [list(r) for r in _grid(rng, 6, 24)]
    for row in grid:
        row[0], row[3], row[4] = 0.6, 1.0, 0.0
        row[2] = row[1]
        row[5] = None
    grid[0][5] = 0.4
    grid[5][6:10] = [None] * 4
    return Fixture(_rows(rng, ids, grid), ids, ids, set())


def _missing() -> Fixture:
    """Ten groups of which six are compared; three skip a quarter of the tasks."""
    rng, ids = random.Random(5), _ids(10)
    grid: list[list[float | None]] = [list(r) for r in _grid(rng, 10, 80)]
    for config, step in ((7, 4), (8, 3), (9, 5)):
        for index in range(0, 80, step):
            grid[config][index] = None
    return Fixture(_rows(rng, ids, grid), ids, ids[:6], set())


def _flat() -> Fixture:
    """Every reward 0.5."""
    ids = _ids(5)
    return Fixture(
        _rows(random.Random(0), ids, [[0.5] * 12 for _ in ids]), ids, ids, set()
    )


#: Fixtures by name. Groups of seven or fewer take the exact ordering count, eight or
#: more the seeded one; the 10 by 330 is the PR 01 benchmark's size.
FIXTURES: dict[str, Callable[[], Fixture]] = {
    "10x330": lambda: _grid_fixture(1, 10, 330),
    "10x147": lambda: _grid_fixture(2, 10, 147),
    "20x330": lambda: _grid_fixture(3, 20, 330),
    "3attempts": _repeated,
    "missing": _missing,
    "edges": _edges,
    "flat": _flat,
    "3groups": lambda: _grid_fixture(13, 3, 120),
    "5groups": lambda: _grid_fixture(15, 5, 200),
    "7groups": lambda: _grid_fixture(17, 7, 150),
    "8groups": lambda: _grid_fixture(18, 8, 150),
}
