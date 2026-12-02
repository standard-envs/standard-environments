"""Decisions that name a fork before any bundle is opened."""

from __future__ import annotations

from typing import cast
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.db.tables.tasks import GENERATED_ORIGIN_APPROVED
from ge_api.services.forks import (
    ForkRefused,
    _fork_stem,
    _free_fork_name,
    fork_identity,
    fork_names,
    fork_state,
    fork_task,
)
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

HELD = UUID(int=9)


def _parent(**overrides: object) -> Task:
    """A parent with the columns fork identity and the early refusals read."""
    values: dict[str, object] = {
        "task_id": UUID(int=1),
        "org": "acme",
        "name": "widget",
        "archive_digest": "sha256:" + "ab" * 32,
        "state": ReviewState.ACCEPTED,
        "generated_origin": None,
    }
    values.update(overrides)
    return Task(**values)


def _caller() -> Principal:
    """A contributor; the early refusals never read the caller."""
    return Principal(user_id="user-1", role=Role.CONTRIBUTOR)


class _HeldNames:
    """The names one stem query would return."""

    def __init__(self, names: list[str]) -> None:
        """Remember the held names."""
        self.names = names

    async def scalars(self, _statement: object = None) -> list[str]:
        """Return those names on every read."""
        # Review note: the org, stem-prefix and base_task_id filters are not
        # pinned. This epic bars asserting SQL text, so the statement is
        # ignored and those filters stay named as uncovered.
        return self.names


class _Occupied:
    """The task id one name query would return, or None when the name is free."""

    def __init__(self, task_id: object) -> None:
        """Remember the held id."""
        self.task_id = task_id

    async def scalar(self, _statement: object = None) -> object:
        """Return that id."""
        # Review note: same as _HeldNames.scalars. The occupied-name lookup's
        # org and name filters are not pinned, and the SQL is not asserted.
        return self.task_id


def _names(names: list[str]) -> AsyncSession:
    """The name query, typed as the session the fork functions ask for."""
    return cast(AsyncSession, _HeldNames(names))


def _occupied(task_id: object) -> AsyncSession:
    """The occupied-name query, typed as the session fork_task asks for."""
    return cast(AsyncSession, _Occupied(task_id))


def _storage() -> ObjectStorage:
    """The early refusals return before storage is opened."""
    return cast(ObjectStorage, object())


def test_a_fork_that_reuses_its_parents_name_is_refused() -> None:
    """A fork has to be a new org/name, not a second row of the parent."""
    with pytest.raises(ForkRefused, match="reuse the parent's name"):
        fork_identity(_parent(), name="widget")


def test_an_org_outside_the_identifier_charset_is_refused() -> None:
    """A slash in the org would be re-split into a different identity."""
    with pytest.raises(ForkRefused, match="fork org"):
        fork_identity(_parent(), name="other", org="acme/lab")


def test_a_name_outside_the_identifier_charset_is_refused() -> None:
    """The name is checked on its own, not only as part of the org."""
    with pytest.raises(ForkRefused, match="fork name"):
        fork_identity(_parent(), name="my widget")


def test_an_explicit_org_is_kept() -> None:
    """A caller who names an org does not inherit the parent's."""
    assert fork_identity(_parent(), name="other", org="lab") == ("lab", "other")


def test_a_missing_org_uses_the_parents() -> None:
    """The common fork stays in the parent's org."""
    assert fork_identity(_parent(), name="other") == ("acme", "other")


def test_an_accepted_ungenerated_fork_stays_accepted() -> None:
    """An accepted parent keeps an ordinary fork accepted."""
    fork = _parent(task_id=UUID(int=2), name="widget-fork", generated_origin=None)
    assert fork_state(fork, _parent()) is ReviewState.ACCEPTED


def test_a_generated_fork_of_an_accepted_parent_stays_in_draft() -> None:
    """A generated origin sends the fork back to draft even from an accepted parent."""
    fork = _parent(
        task_id=UUID(int=2),
        name="widget-fork",
        generated_origin=GENERATED_ORIGIN_APPROVED,
    )
    assert fork_state(fork, _parent()) is ReviewState.DRAFT


def test_a_fork_of_a_draft_parent_stays_in_draft() -> None:
    """A parent that is not accepted cannot produce an accepted fork."""
    fork = _parent(task_id=UUID(int=2), name="widget-fork")
    assert fork_state(fork, _parent(state=ReviewState.DRAFT)) is ReviewState.DRAFT


def test_a_fork_stem_replaces_runs_outside_the_charset() -> None:
    """Spaces and other runs become one dash, and the edges are stripped."""
    assert _fork_stem("hello world") == "hello-world"
    assert _fork_stem("._-hello-_.") == "hello"


def test_a_fork_stem_with_no_identifier_characters_is_task() -> None:
    """A name that strips to nothing still has a stem."""
    assert _fork_stem("___") == "task"


async def test_a_free_stem_takes_the_first_fork_name() -> None:
    """Nothing held means the name is the stem plus -fork."""
    assert await _free_fork_name(_names([]), "acme", "widget") == "widget-fork"


async def test_a_stem_whose_first_two_fork_names_are_taken_takes_the_third() -> None:
    """The counter moves past every held name, not only the first collision."""
    held = ["widget-fork", "widget-fork-2"]
    assert await _free_fork_name(_names(held), "acme", "widget") == "widget-fork-3"


async def test_a_long_stem_is_cut_so_the_fork_name_fits() -> None:
    """The stem gives up characters so stem plus -fork is 128."""
    chosen = await _free_fork_name(_names([]), "acme", "a" * 200)
    assert len(chosen) == 128
    assert chosen.endswith("-fork")


async def test_two_parents_do_not_share_a_fork_name() -> None:
    """A name reserved earlier in the batch is held for the next parent."""
    first, second = UUID(int=1), UUID(int=2)
    names = await fork_names(
        _names([]), "acme", [(second, "widget"), (first, "widget")]
    )
    assert names[first] == "widget-fork"
    assert names[second] == "widget-fork-2"


async def test_a_parent_without_an_archive_is_refused() -> None:
    """There is nothing to copy when the parent has no archive."""
    with pytest.raises(ForkRefused, match="no archive_digest"):
        await fork_task(
            _occupied(None),
            _storage(),
            _caller(),
            _parent(archive_digest=None),
            name="other",
            org="acme",
        )


async def test_a_name_something_already_holds_is_refused() -> None:
    """A fork does not become the next version of a task that already has the name."""
    with pytest.raises(ForkRefused, match="already exists"):
        await fork_task(
            _occupied(HELD),
            _storage(),
            _caller(),
            _parent(),
            name="other",
            org="acme",
        )
