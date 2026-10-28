"""The reward map reads a trial's dimensions as a score and a solved flag."""

from ge_core.reward_map import (
    DEFAULT_ROW,
    RewardMapRow,
    project_reward,
    resolve_reward_row,
)

DEEP_SWE = RewardMapRow(score="f2p")


def test_default_row_is_today_reward_is_score_and_one_is_solved() -> None:
    """Without a row, `reward` is the score and `reward >= 1` is solved."""
    assert project_reward({"reward": 0.5}, DEFAULT_ROW).score == 0.5
    assert project_reward({"reward": 0.5}, DEFAULT_ROW).solved is False
    assert project_reward({"reward": 1.0}, DEFAULT_ROW).solved is True


def test_deep_swe_scores_the_f2p_fraction_and_solves_on_reward() -> None:
    """59 of 60 f2p tests is 0.98 and unsolved; the resolved flag stays `reward`."""
    projected = project_reward({"reward": 0.0, "f2p": 59 / 60, "p2p": 1.0}, DEEP_SWE)
    assert (projected.score, projected.solved) == (59 / 60, False)


def test_a_trial_without_the_named_dimension_falls_back_to_reward() -> None:
    """A bundle whose `reward` is already the mean has no `f2p` and reads as is."""
    projected = project_reward({"reward": 0.75}, DEEP_SWE)
    assert (projected.score, projected.solved) == (0.75, False)


def test_a_sentinel_score_is_not_scored() -> None:
    """A grader's -1 is never a score and never solved."""
    projected = project_reward({"reward": -1.0}, RewardMapRow(sentinel=-1.0))
    assert (projected.score, projected.solved, projected.unscored) == (None, None, True)


def test_dataset_row_wins_over_family_row_and_unknown_is_default() -> None:
    """A dataset's own row first, then its family's, else the default."""
    assert resolve_reward_row(["datacurve/deep-swe-1-1"], ["adopt-harbor"]) == DEEP_SWE
    assert resolve_reward_row(["x/y"], ["compose-swe"]).score == "pass_fraction"
    assert resolve_reward_row(["x/y"], ["adopt-harbor"]) == DEFAULT_ROW
