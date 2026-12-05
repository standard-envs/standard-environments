"""Saved comparison groups preserve authorization and valid selections."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from ge_api.schemas import (
    LeaderboardComparisonGroup,
    LeaderboardGroupRunChoice,
    LeaderboardGroupsRead,
    LeaderboardGroupTaskChoice,
)
from ge_api.services import leaderboard_groups as subject
from ge_api.services.custom_benchmarks import CustomBenchmarkInvalid

FIRST = UUID("00000000-0000-0000-0000-000000000001")
SECOND = UUID("00000000-0000-0000-0000-000000000002")
UNKNOWN = UUID("00000000-0000-0000-0000-000000000003")
GROUP = UUID("00000000-0000-0000-0000-000000000004")
RUN = UUID("00000000-0000-0000-0000-000000000005")


def _group(**changes: object) -> LeaderboardComparisonGroup:
    """A comparison over one visible family and an observed harness version."""
    values = {
        "group_id": GROUP,
        "name": " Comparison ",
        "task_ids": [FIRST],
        "run_group_ids": [RUN],
        "task_version_from": 1,
        "task_version_to": 3,
        "harness_versions": {"codex": ["1.0"]},
    }
    return LeaderboardComparisonGroup.model_validate(values | changes)


def _current(
    groups: list[LeaderboardComparisonGroup] | None = None,
) -> LeaderboardGroupsRead:
    """The task, run and harness choices visible to this editor."""
    return LeaderboardGroupsRead(
        version="v1",
        archived=False,
        groups=groups or [],
        tasks=[
            LeaderboardGroupTaskChoice(
                task_id=FIRST, task_name="one", org="org", versions=[1, 2]
            )
        ],
        run_groups=[
            LeaderboardGroupRunChoice(
                group_id=RUN,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                eligible_trials=2,
            )
        ],
        task_versions=[1, 2],
        harness_versions={"codex": ["1.0"]},
        harness_models={"codex": {"1.0": [("openai", "model-a")]}},
    )


@pytest.mark.parametrize(
    ("changes", "selected", "visible", "runs", "expected"),
    [
        ({}, {FIRST: ("org", "one")}, {("org", "one")}, {RUN}, False),
        ({"task_ids": []}, {}, set(), {RUN}, True),
        ({}, {}, {("org", "one")}, {RUN}, True),
        (
            {"task_ids": [FIRST, SECOND]},
            {FIRST: ("org", "one"), SECOND: ("org", "one")},
            {("org", "one")},
            {RUN},
            True,
        ),
        ({}, {FIRST: ("org", "private")}, {("org", "one")}, {RUN}, True),
        ({}, {FIRST: ("org", "one")}, {("org", "one")}, set(), True),
        ({"legacy": True}, {}, set(), set(), False),
    ],
)
def test_unavailable_groups_do_not_publish_partial_results(
    changes, selected, visible, runs, expected
) -> None:
    """A group needs each distinct visible family and each explicitly saved run."""
    assert (
        subject.group_unavailable(_group(**changes), selected, visible, runs)
        is expected
    )


def test_removed_members_drop_known_families_but_keep_unknowns_for_refusal() -> None:
    """An unknown saved task remains visible to the later availability check."""
    group = _group(task_ids=[FIRST, SECOND, UNKNOWN])
    selected = {FIRST: ("org", "one"), SECOND: ("org", "removed")}
    result = subject.without_removed_members(
        group, selected, frozenset({("org", "one")})
    )
    assert result.task_ids == [FIRST, UNKNOWN]
    assert group.task_ids == [FIRST, SECOND, UNKNOWN]
    assert subject.without_removed_members(group, selected, None) is group
    assert subject.without_removed_members(
        _group(legacy=True), selected, frozenset()
    ).legacy


def test_saved_family_identity_wins_and_only_unreadable_aliases_are_replaced() -> None:
    """A saved family's identity survives version changes and hidden task IDs."""
    group = _group(task_ids=[FIRST, SECOND])
    definitions = {
        str(GROUP): {
            "task_families": {
                str(FIRST): ["old-org", "one"],
                str(UNKNOWN): ["x", "ignored"],
            }
        }
    }
    rows = [
        (SimpleNamespace(task_id=FIRST, org="new-org", name="one"),),
        (SimpleNamespace(task_id=SECOND, org="org", name="two"),),
    ]
    selected = subject.selected_families(definitions, group, rows)
    assert selected == {FIRST: ("old-org", "one"), SECOND: ("org", "two")}
    visible = [SimpleNamespace(task_id=UNKNOWN, org="old-org", name="one")]
    saved = [
        (SimpleNamespace(task_id=FIRST), False),
        (SimpleNamespace(task_id=SECOND), True),
    ]
    assert subject._visible_aliases(selected, visible, saved) == {
        ("old-org", "one"): str(UNKNOWN),
        ("org", "two"): str(SECOND),
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"task_ids": []}, "unique visible task families"),
        ({"task_ids": [FIRST, FIRST]}, "unique visible task families"),
        ({"task_ids": [UNKNOWN]}, "unique visible task families"),
        ({"task_version_from": 3, "task_version_to": 1}, "From must not exceed To"),
        ({"run_group_ids": []}, "visible contributing run groups"),
        ({"run_group_ids": [UNKNOWN]}, "visible contributing run groups"),
        ({"harness_versions": {"codex": ["1.0", "1.0"]}}, "at least one version"),
        ({"harness_versions": {"codex": ["unseen"]}}, "observed harness versions"),
        (
            {"harness_models": {"codex": {"1.0": [("openai", "unseen")]}}},
            "observed models",
        ),
    ],
)
def test_group_validation_refuses_invalid_evidence_choices(changes, message) -> None:
    """A comparison cannot save hidden tasks, runs, versions or model choices."""
    with pytest.raises(CustomBenchmarkInvalid, match=message):
        subject.validate_groups(_current(), [_group(**changes)])


def test_group_validation_keeps_only_allowed_model_versions_and_unique_pairs() -> None:
    """A saved group normalizes its name and drops model lists for other versions."""
    group = _group(
        harness_models={
            "codex": {
                "1.0": [("openai", "model-a"), ("openai", "model-a")],
                "2.0": [("other", "model")],
            }
        }
    )
    subject.validate_groups(_current(), [group])
    assert group.name == "Comparison"
    assert group.harness_models == {"codex": {"1.0": [("openai", "model-a")]}}


def test_unavailable_saved_group_can_be_kept_but_not_edited() -> None:
    """An inaccessible group's original definition is retained unchanged."""
    saved = _group(name="Saved", unavailable=True)
    current = _current([saved])
    subject.validate_groups(current, [saved.model_copy(deep=True)])
    changed = saved.model_copy(update={"name": "Changed"})
    with pytest.raises(CustomBenchmarkInvalid, match="evidence is unavailable"):
        subject.validate_groups(current, [changed])
