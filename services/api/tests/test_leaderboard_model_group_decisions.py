"""Model-group selection and visibility decisions without persisted rows."""

from types import SimpleNamespace
from uuid import UUID

import pytest

from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import leaderboard_model_groups as subject
from ge_api.services.custom_benchmarks import CustomBenchmarkInvalid
from ge_api.services.leaderboard_scoring import BenchmarkRevisionNotFound

FIRST = UUID("00000000-0000-0000-0000-000000000001")
SECOND = UUID("00000000-0000-0000-0000-000000000002")
OTHER_VERSION = UUID("00000000-0000-0000-0000-000000000003")
GROUP = UUID("00000000-0000-0000-0000-000000000004")


def _task(task_id: UUID, name: str, version: int = 1) -> SimpleNamespace:
    """A visible task's identity and version, as the settings reader needs them."""
    return SimpleNamespace(task_id=task_id, org="org", name=name, version=version)


def _context(
    *,
    tasks: list[object] | None = None,
    members: object = None,
    definition: object = None,
) -> subject.ModelGroupContext:
    """A dataset or benchmark setup with no stored model groups."""
    owner = subject.ModelGroupOwner(
        owner_id=FIRST, principal=SimpleNamespace(is_admin=False)
    )
    row = None if definition is None else SimpleNamespace(definition=definition)
    return subject.ModelGroupContext(
        owner=owner,
        evidence=None,
        tasks=tasks or [],
        row=row,
        groups=[],
        members=members,
    )


def _group(**changes: object) -> LeaderboardModelGroupDefinition:
    """An allowed model group with an ordered inclusive task version range."""
    values = {
        "group_id": GROUP,
        "name": " Model A ",
        "model_provider": "openai",
        "model_name": "model-a",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 3,
        "harness_versions": {"codex": ["1.0", "2.0"]},
    }
    return LeaderboardModelGroupDefinition.model_validate(values | changes)


def _body(
    task_ids: list[UUID], groups: list[LeaderboardModelGroupDefinition]
) -> LeaderboardModelSettingsWrite:
    """A settings write with its client concurrency token."""
    return LeaderboardModelSettingsWrite(version="v1", task_ids=task_ids, groups=groups)


def test_benchmark_follows_only_a_complete_current_member_selection() -> None:
    """Selecting all benchmark families follows later members; a subset stays fixed."""
    tasks = [_task(FIRST, "first"), _task(SECOND, "second")]
    context = _context(
        tasks=tasks, members=frozenset({("org", "first"), ("org", "second")})
    )
    group = _group()
    all_selected = subject.validate_model_settings(
        context, _body([SECOND, FIRST], [group])
    )
    assert all_selected == {
        "task_ids": [str(SECOND), str(FIRST)],
        "task_families": {str(SECOND): ["org", "second"], str(FIRST): ["org", "first"]},
        "follows_members": True,
    }
    assert group.name == "Model A"
    assert "follows_members" not in subject.validate_model_settings(
        context, _body([FIRST], [_group()])
    )
    assert "follows_members" not in subject.validate_model_settings(
        _context(tasks=tasks), _body([FIRST, SECOND], [_group()])
    )


@pytest.mark.parametrize(
    ("task_ids", "tasks", "groups", "message"),
    [
        ([], [_task(FIRST, "one")], [_group()], "at least one"),
        ([FIRST, FIRST], [_task(FIRST, "one")], [_group()], "each task family once"),
        ([SECOND], [_task(FIRST, "one")], [_group()], "visible task families"),
        (
            [FIRST, OTHER_VERSION],
            [_task(FIRST, "one"), _task(OTHER_VERSION, "one", 2)],
            [_group()],
            "each task family once",
        ),
        (
            [FIRST],
            [_task(FIRST, "one")],
            [_group(), _group(group_id=SECOND, name="model a")],
            "unique group names",
        ),
        (
            [FIRST],
            [_task(FIRST, "one")],
            [_group(task_version_from=3, task_version_to=1)],
            "inclusive and ordered",
        ),
        (
            [FIRST],
            [_task(FIRST, "one")],
            [_group(harness_versions={"codex": ["1.0", "1.0"]})],
            "allowed harness versions",
        ),
        (
            [FIRST],
            [_task(FIRST, "one")],
            [_group(model_provider=" ")],
            "model provider",
        ),
    ],
)
def test_invalid_model_group_settings_are_refused(
    task_ids, tasks, groups, message
) -> None:
    """A save rejects unavailable or ambiguous tasks and invalid group boundaries."""
    with pytest.raises(CustomBenchmarkInvalid, match=message):
        subject.validate_model_settings(_context(tasks=tasks), _body(task_ids, groups))


def test_following_setup_keeps_saved_families_and_adds_new_members() -> None:
    """New member families join without changing the saved identity of an old one."""
    tasks = [_task(FIRST, "one"), _task(OTHER_VERSION, "one", 2), _task(SECOND, "two")]
    definition = {
        "task_ids": [str(FIRST)],
        "task_families": {str(FIRST): ["org", "one"]},
        "follows_members": True,
    }
    context = _context(
        tasks=tasks,
        members=frozenset({("org", "one"), ("org", "two")}),
        definition=definition,
    )
    assert subject.setup_families(context) == {
        ("org", "one"): str(FIRST),
        ("org", "two"): str(SECOND),
    }
    assert subject._newest_tasks(context)[("org", "one")].task_id == OTHER_VERSION


def test_saved_invisible_family_is_refused_instead_of_silently_omitted() -> None:
    """An inaccessible saved family cannot produce a partial model leaderboard."""
    definition = {
        "task_ids": [str(FIRST)],
        "task_families": {str(FIRST): ["other", "private"]},
    }
    context = _context(tasks=[_task(SECOND, "visible")], definition=definition)
    with pytest.raises(BenchmarkRevisionNotFound, match="unavailable"):
        subject.setup_families(context)
