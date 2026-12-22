"""The Analyze board's frontier rows: which tasks a run group's reward, cost and time
come from on each card, and who is ranked on them."""

import statistics

import pytest

from ge_api.services.analyze_statistics import mean_interval
from ge_api.services.analyze_stats import frontier_rows

#: The stored measures the two frontier cards set against reward.
COST, WALL = "cost_usd", "wall_seconds"


def _cells(board):
    """Cells as the build reads them: one per configuration, key and task with a value;
    None stands for a task the measure was not recorded on."""
    return [
        {"config": config, "key": key, "task": f"o/t{i}", "mean": mean, "n": 1}
        for config, measures in board.items()
        for key, means in measures.items()
        for i, mean in enumerate(means)
        if mean is not None
    ]


def _rows(board, finished=None):
    """The board's frontier rows by configuration, every one complete unless named."""
    rows = frontier_rows(_cells(board), list(board) if finished is None else finished)
    return {row["config"]: row for row in rows}


def _front(rows, mark="cost_frontier"):
    """The configurations a card's step joins."""
    return {config for config, row in rows.items() if row[mark]}


#: As on RandomBench (2026-12-22), where 12 of 16 groups lacked a cost on 1 to 7 of 362
#: tasks: `best` is cheapest and strongest and lacks the cost of the last, dear task.
HOLED = {
    "best": {"reward": [0.9, 0.8, 0.7, 0.0], COST: [1.0, 1.0, 1.0, None]},
    "mid": {"reward": [0.6, 0.6, 0.6, 1.0], COST: [2.0, 2.0, 2.0, 50.0]},
    "low": {"reward": [0.3, 0.3, 0.3, 1.0], COST: [3.0, 3.0, 3.0, 90.0]},
}


def test_a_group_missing_one_cost_is_ranked_on_the_tasks_all_groups_share():
    """`best` leads on the three shared tasks, and every point is read from them."""
    rows = _rows(HOLED)
    assert _front(rows) == {"best"}
    points = {config: row["points"]["cost"] for config, row in rows.items()}
    assert {c: (p["value"], p["tasks"], p["shared"]) for c, p in points.items()} == {
        "best": (1.0, 3, True),
        "mid": (2.0, 3, True),
        "low": (3.0, 3, True),
    }
    assert points["mid"]["reward"] == pytest.approx(0.6)
    assert rows["mid"]["cost_per_tenth"] == pytest.approx(2.0 / 6)


def test_a_rows_own_figures_stay_over_all_its_tasks():
    """The lineup picker prints them beside the leaderboard's, so they do not move."""
    mid = _rows(HOLED)["mid"]
    assert mid["reward"] == pytest.approx(0.7)
    assert mid["cost"] == pytest.approx(14.0)


@pytest.mark.parametrize(("costs", "drawn"), [(0, False), (1, False), (2, True)])
def test_a_group_with_a_cost_on_under_half_its_tasks_is_left_out_first(costs, drawn):
    """It has no point or Cost per 0.1, and cannot shrink the others' shared tasks;
    exactly half stays in, and then the others are read on its two tasks."""
    thin = [1.0] * costs + [None] * (4 - costs)
    board = {
        "a": {"reward": [0.5] * 4, COST: [2.0] * 4},
        "b": {"reward": [0.6] * 4, COST: [3.0] * 4},
        "thin": {"reward": [0.9] * 4, COST: thin},
    }
    rows = _rows(board)
    assert rows["a"]["points"]["cost"]["tasks"] == (2 if drawn else 4)
    assert _front(rows) == ({"thin"} if drawn else {"a", "b"})
    assert (rows["thin"]["points"]["cost"] is not None) is drawn
    assert (rows["thin"]["cost_per_tenth"] is not None) is drawn


@pytest.mark.parametrize("overlap", [1, 2])
def test_no_group_is_ranked_when_the_shared_tasks_are_under_half_the_board(overlap):
    """On one shared task of four each point is read from the group's own costed tasks;
    on two, half the board, the groups are ranked."""
    late = [None] * (3 - overlap) + [4.0] * (1 + overlap)
    board = {
        "a": {"reward": [0.2, 0.4, 0.6, 0.8], COST: [1.0, 2.0, 3.0, None]},
        "b": {"reward": [0.2, 0.4, 0.6, 0.9], COST: late},
    }
    rows = _rows(board)
    point = rows["a"]["points"]["cost"]
    if overlap == 2:
        assert _front(rows) and point["shared"] and point["tasks"] == 2
        return
    assert _front(rows) == set()
    assert (point["value"], point["tasks"], point["shared"]) == (2.0, 3, False)
    assert point["reward"] == pytest.approx(0.4)
    assert rows["a"]["cost_per_tenth"] == pytest.approx(0.5)


def test_a_group_short_of_a_round_keeps_its_own_point_and_is_not_ranked():
    """It neither shrinks the shared tasks nor knocks a complete group off the step."""
    board = HOLED | {"partial": {"reward": [1.0, None, None, None], COST: [0.1]}}
    rows = _rows(board, finished=list(HOLED))
    point = rows["partial"]["points"]["cost"]
    assert (point["value"], point["tasks"], point["shared"]) == (0.1, 1, False)
    assert rows["best"]["points"]["cost"]["tasks"] == 3
    assert _front(rows) == {"best"} and not rows["partial"]["complete"]


def test_waiting_time_is_a_median_on_its_own_shared_tasks():
    """A cost missing on a task leaves that task in the waiting-time card, whose reward
    carries its own tasks' t interval; `b` is cheaper but slower, so off that step."""
    rewards = [0.1, 0.5, 0.6, 0.9]
    board = {
        "a": {"reward": rewards, COST: [1.0, None, 1.0, 1.0], WALL: [9, 1, 2, None]},
        "b": {"reward": [0.2] * 4, COST: [0.5] * 4, WALL: [5, 5, 5, 5]},
    }
    rows = _rows(board)
    assert _front(rows, "time_frontier") == {"a"} and _front(rows) == {"a", "b"}
    point = rows["a"]["points"]["wall"]
    assert (point["value"], point["tasks"], point["shared"]) == (2, 3, True)
    read = rewards[:3]
    low, high = mean_interval(statistics.fmean(read), statistics.stdev(read), 3)
    assert (point["ci_low"], point["ci_high"]) == pytest.approx((low, high))


def test_a_free_group_is_ranked_and_a_zero_reward_has_no_cost_per_tenth():
    """A self-hosted group records $0, which is a cost; nothing divides by no reward."""
    board = {
        "free": {"reward": [0.5, 0.5], COST: [0.0, 0.0]},
        "nil": {"reward": [0.0, 0.0], COST: [1.0, 1.0]},
    }
    rows = _rows(board)
    assert _front(rows) == {"free"} and rows["free"]["cost_per_tenth"] == 0
    assert rows["nil"]["cost_per_tenth"] is None
    # One task gives a mean and no interval.
    one = _rows({"solo": {"reward": [0.5], COST: [1.0]}})["solo"]["points"]["cost"]
    assert (one["tasks"], one["ci_low"], one["ci_high"]) == (1, None, None)


def test_a_group_nothing_scored_has_no_point_and_empties_no_shared_set():
    """A group with only failures has cells and no reward; the others are ranked."""
    board = {"failed": {"agent_failure": [1, 1, 1, 1]}} | HOLED
    rows = _rows(board)
    assert rows["failed"]["points"] == {"cost": None, "wall": None}
    assert rows["failed"]["reward"] is None
    assert _front(rows) == {"best"}
    assert _rows({}) == {}
