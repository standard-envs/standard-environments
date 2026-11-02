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
    assert project_reward({"reward": 0.5}, DEFAULT_ROW, worked=True).score == 0.5
    assert project_reward({"reward": 0.5}, DEFAULT_ROW, worked=True).solved is False
    assert project_reward({"reward": 1.0}, DEFAULT_ROW, worked=True).solved is True


def test_deep_swe_scores_the_f2p_fraction_and_solves_on_reward() -> None:
    """59 of 60 f2p tests is 0.98 and unsolved; the resolved flag stays `reward`."""
    projected = project_reward(
        {"reward": 0.0, "f2p": 59 / 60, "p2p": 1.0}, DEEP_SWE, worked=True
    )
    assert (projected.score, projected.solved) == (59 / 60, False)


def test_a_trial_without_the_named_dimension_falls_back_to_reward() -> None:
    """A bundle whose `reward` is already the mean has no `f2p` and reads as is."""
    projected = project_reward({"reward": 0.75}, DEEP_SWE, worked=True)
    assert (projected.score, projected.solved) == (0.75, False)


def test_a_sentinel_score_after_agent_work_is_a_zero() -> None:
    """SCALER's grade.py writes -1 for a wrong answer as for no answer: after agent
    work it scores 0, unsolved, never -1 in a mean."""
    projected = project_reward(
        {"reward": -1.0}, RewardMapRow(sentinel=-1.0), worked=True
    )
    assert (projected.score, projected.solved, projected.unscored) == (
        0.0,
        False,
        False,
    )


def test_a_sentinel_score_without_agent_output_is_not_scored() -> None:
    """A -1 whose agent produced no output is not counted, as a no-answer is not."""
    projected = project_reward(
        {"reward": -1.0}, RewardMapRow(sentinel=-1.0), worked=False
    )
    assert (projected.score, projected.solved, projected.unscored) == (None, None, True)


def test_dataset_row_wins_over_family_row_and_unknown_is_default() -> None:
    """A dataset's own row first, then its family's, else the default."""
    assert resolve_reward_row(["datacurve/deep-swe-1-1"], ["adopt-harbor"]) == DEEP_SWE
    assert resolve_reward_row(["x/y"], ["compose-swe"]).score == "pass_fraction"
    assert resolve_reward_row(["x/y"], ["adopt-harbor"]) == DEFAULT_ROW


def test_automationbench_scores_partial_credit_and_solves_on_reward() -> None:
    """automationbench's check.py writes `reward` = task_completed_correctly beside
    upstream's `partial_credit`; the grade is the partial credit."""
    row = resolve_reward_row(["automationbench/automationbench"], ["automationbench"])
    recorded = {"reward": 0.0, "partial_credit": 0.75, "task_completed_correctly": 0.0}
    projected = project_reward(recorded, row, worked=True)
    assert (projected.score, projected.solved) == (0.75, False)


def test_a_regenerated_bundle_is_solved_by_its_own_flag_not_by_reward_one() -> None:
    """Plugin templates write `reward` as the mean and the verdict apart (swe-class
    grade.py `resolved`; spreadsheet-golden judge_chart.py `all_pass` at 0.7)."""
    swe = resolve_reward_row(["x/y"], ["swe-class"])
    broken_p2p = {"reward": 1.0, "resolved": 0.0, "f2p": 1.0, "p2p": 0.5}
    assert project_reward(broken_p2p, swe, worked=True).solved is False
    viz = resolve_reward_row(["x/y"], ["spreadsheet-golden"])
    assert (
        project_reward(
            {"reward": 0.8, "acc": 0.8, "all_pass": 1.0}, viz, worked=True
        ).solved
        is True
    )


def test_an_older_bundle_without_the_flag_reads_reward_for_both() -> None:
    """A bundle published before its template wrote the flag solves on `reward`."""
    swe = resolve_reward_row(["x/y"], ["swe-class"])
    assert project_reward({"reward": 1.0}, swe, worked=True).solved is True


def test_spreadsheet_golden_scores_modified_cells_and_passes_on_accuracy() -> None:
    """test.sh's accuracy is 1 only at 100% modification and 99.8% regression; the
    mean is modification_accuracy, as the f2p fraction is for SWE."""
    row = resolve_reward_row(["x/y"], ["spreadsheet-golden"])
    recorded = {
        "reward": 0.0,
        "modification_accuracy": 0.9885,
        "regression_accuracy": 0.9869,
    }
    projected = project_reward(recorded, row, worked=True)
    assert (projected.score, projected.solved) == (0.9885, False)
