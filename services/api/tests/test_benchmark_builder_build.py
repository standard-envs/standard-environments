"""The builder's stored list, its chunked build, the chat's state and the build lock."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from benchmark_builder_tools_support import (
    FIELDS,
    OWNER,
    _benchmark,
    _build,
    _builder,
    _Chain,
    _conversation,
    _fork,
    _Identity,
    _list_args,
    _ListRow,
    _Member,
    _member,
    _Named,
    _Result,
    _Session,
    _Store,
    _stored_list,
    _task,
)
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

import ge_api.services.benchmark_builder_tools as builder
from ge_api.db.tables import (
    CustomBenchmark,
)
from ge_api.db.tables.task_qa import (
    TaskQaProposal,
    TaskQaSession,
)
from ge_api.services.benchmark_builder_tools import (
    lock_built_benchmark,
)
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    CustomBenchmarkConflict,
    MembersChanged,
)
from ge_api.services.fork_admission import fork_admission_scope
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.storage import ObjectStorage


async def test_a_pick_held_by_an_unedited_or_kept_member_is_not_forked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unedited fork or a kept edit stands for its pick, a settled pick stays
    settled, and the rest wait in list order."""
    held, edited, settled, first, last = (
        _task(name) for name in ("held", "edited", "settled", "first", "last")
    )
    unedited = _member(_fork(held), follows=held.digest)
    kept = _member(_fork(edited), follows=edited.digest)
    chat = _conversation()
    listing = _stored_list(
        chat,
        [first, held, edited, settled, last],
        keep=[kept.task_id],
        result={"picks": {str(settled.task_id): {"status": "refused", "detail": "no"}}},
    )
    _Store(monkeypatch, unedited=[unedited.task_id])

    statuses, missing = await builder._missing(
        cast(AsyncSession, _Session()),
        OWNER,
        cast(ObjectStorage, object()),
        listing,
        cast(dict[UUID, Any], {row.task_id: row for row in (unedited, kept)}),
    )

    assert missing == [first.task_id, last.task_id]
    assert statuses[str(held.task_id)] == {
        "status": "added",
        "fork_id": unedited.task_id,
    }
    assert statuses[str(edited.task_id)] == {"status": "added", "fork_id": kept.task_id}
    assert statuses[str(settled.task_id)]["status"] == "refused"


async def test_a_shown_list_stores_each_picks_version_and_the_checked_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list keeps each pick's catalog version and required keys, the fields as the
    form check left them, and tells a watching page it changed."""
    keyed = _task("keyed", declared_env_names=["OPENAI_API_KEY"])
    keyless = _task("keyless")
    store = _Store(monkeypatch, catalog=[keyed, keyless])
    session = _Session()
    args = _list_args(
        [keyed, keyless], name="  Ledger tasks ", tags=[" audit ", "audit"]
    )

    answer = await _builder(session).show_picks(args)

    (listing,) = session.added
    assert answer == {
        "list_id": listing.proposal_id,
        "status": "proposed",
        "instruction": builder.SHOWN,
    }
    assert [(pick["digest"], pick["required_keys"]) for pick in listing.changes] == [
        (keyed.digest, ["OPENAI_API_KEY"]),
        (keyless.digest, []),
    ]
    assert (
        listing.experiment["fields"]["name"],
        listing.experiment["fields"]["tags"],
    ) == (
        "Ledger tasks",
        ("audit",),
    )
    assert store.events == [("proposal", {"proposal_id": str(listing.proposal_id)})]


async def test_a_retried_list_returns_the_stored_one_and_a_changed_one_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry repeating the call gets the stored list back without a second row; the
    same request id with another list is a 409."""
    pick = _task("ledger")
    _Store(monkeypatch, catalog=[pick])
    args = _list_args([pick])
    first = _Session()
    await _builder(first).show_picks(args)
    (stored,) = first.added

    again = _Session(scalar=[stored])
    answer = await _builder(again).show_picks(dict(args))
    changed = _Session(scalar=[stored])
    with pytest.raises(HTTPException) as conflict:
        await _builder(changed).show_picks(args | {"description": "another list"})

    assert (answer, again.added) == (
        {"list_id": stored.proposal_id, "status": "proposed"},
        [],
    )
    assert conflict.value.status_code == 409


@pytest.mark.parametrize(
    "overrides, detail",
    [
        ({"domain_keys": []}, "domain_keys: "),
        ({"name": "   "}, "name is required"),
    ],
)
async def test_a_list_the_benchmark_form_would_refuse_is_not_stored(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any], detail: str
) -> None:
    """The form's own check and the registry check both refuse before a list is kept."""
    pick = _task("ledger")
    _Store(monkeypatch, catalog=[pick])
    session = _Session()

    with pytest.raises(HTTPException) as refused:
        await _builder(session).show_picks(_list_args([pick], **overrides))

    assert refused.value.status_code == 422
    assert str(refused.value.detail).startswith(detail)
    assert session.added == []


@pytest.mark.parametrize(
    "picks, keep, detail",
    [
        ("twice", [], "A task may appear only once"),
        ("none", [], "A list needs at least one task"),
        ("outside", [], "Not current, public and admitted: "),
        ("unadmitted", [], "Not current, public and admitted: "),
    ],
)
async def test_a_list_of_unusable_picks_is_refused(
    monkeypatch: pytest.MonkeyPatch, picks: str, keep: list[UUID], detail: str
) -> None:
    """A repeated pick, an empty list, and a pick outside the catalog or unable to run
    are refused."""
    pick = _task("ledger")
    usable = picks in ("twice", "none")
    _Store(
        monkeypatch,
        catalog=[pick] if usable else [],
        unadmitted=[pick] if picks == "unadmitted" else [],
    )
    chosen = {"twice": [pick, pick], "none": []}.get(picks, [pick])
    session = _Session()

    with pytest.raises(HTTPException) as refused:
        await _builder(session).show_picks(_list_args(chosen, keep=keep))

    assert str(refused.value.detail).startswith(detail)
    assert session.added == []


async def test_a_list_may_keep_only_members_of_the_chats_benchmark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kept task must be a live member, and is stored with its member name."""
    benchmark = _benchmark()
    member = _member(_fork(_task("held")))
    stranger = uuid4()
    pick = _task("ledger")
    _Store(monkeypatch, catalog=[pick], members=[member], benchmark=benchmark)
    chat = _conversation(benchmark.benchmark_id)

    with pytest.raises(HTTPException) as refused:
        await _builder(_Session(), chat).show_picks(
            _list_args([pick], keep=[str(member.task_id), str(stranger)])
        )
    session = _Session()
    await _builder(session, chat).show_picks(
        _list_args([pick], keep=[str(member.task_id)])
    )

    assert refused.value.detail == f"Not members: {stranger}"
    assert session.added[0].experiment["keep"] == [
        {"task_id": str(member.task_id), "name": member.name}
    ]


@pytest.mark.parametrize(
    "state, reason",
    [
        ({"gone": True}, "deleted"),
        ({"archived_at": datetime.now(UTC)}, "archived"),
        ({"deletion_started_at": datetime.now(UTC)}, "archived"),
        ({"visibility": "public"}, "published"),
    ],
)
async def test_a_list_for_a_benchmark_the_chat_cannot_change_is_refused(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any], reason: str
) -> None:
    """A deleted, archived, deleting or published benchmark refuses a new list."""
    gone = state.pop("gone", False)
    benchmark = _benchmark(**state)
    pick = _task("ledger")
    _Store(monkeypatch, catalog=[pick], benchmark=None if gone else benchmark)
    session = _Session()

    answer = await _builder(session, _conversation(benchmark.benchmark_id)).show_picks(
        _list_args([pick])
    )

    assert (answer["status"], answer["reason"]) == ("refused", reason)
    assert session.added == []


async def test_a_first_build_makes_the_benchmark_and_orders_the_forks_as_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first build makes the benchmark without marking its board, records it on the
    chat, writes its fields, and orders the forks as listed, storing them as members."""
    first, second = _task("first"), _task("second")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[first, second], benchmark=benchmark)
    store.forks = {first.task_id: _fork(first), second.task_id: _fork(second)}
    chat = _conversation()
    listing = _stored_list(chat, [second, first])
    ordered = [store.forks[second.task_id].task_id, store.forks[first.task_id].task_id]

    answer, _ = await _build(store, chat, [listing], listing)

    assert (answer["status"], answer["remaining"]) == ("built", 0)
    assert chat.built_benchmark_id == benchmark.benchmark_id
    assert store.created == [(BenchmarkFields(**FIELDS), False)]
    assert store.orders == [ordered]
    assert listing.result["members"] == [str(task_id) for task_id in ordered]
    assert (listing.status, listing.result["fields_written"]) == ("built", True)


async def test_an_unknown_list_is_not_built(monkeypatch: pytest.MonkeyPatch) -> None:
    """A list id this chat never stored is not found."""
    _Store(monkeypatch)
    chat = _conversation()
    shown = _stored_list(chat, [_task("ledger")])
    other = _stored_list(chat, [_task("ledger")])

    with pytest.raises(HTTPException) as missing:
        await _build(_Store(monkeypatch), chat, [shown], other)
    assert missing.value.status_code == 404


@pytest.mark.parametrize("case", ["replaced", "same_turn"])
async def test_a_replaced_or_unanswered_list_is_not_built(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A list a later one replaced names the latest, and a list shown in this turn
    waits for the user's reply."""
    store = _Store(monkeypatch, catalog=[_task("ledger")], benchmark=_benchmark())
    chat = _conversation()
    turn = uuid4()
    listing = _stored_list(
        chat,
        [_task("ledger")],
        turn=turn,
        status="replaced" if case == "replaced" else "proposed",
    )
    latest = _stored_list(chat, [_task("audit")])

    answer, _ = await _build(
        store,
        chat,
        [listing, latest],
        listing,
        turn=turn if case == "same_turn" else None,
    )

    if case == "replaced":
        assert answer == {
            "status": "refused",
            "reason": "replaced",
            "latest": latest.proposal_id,
        }
    else:
        assert answer == {"status": "refused", "reason": "not_confirmed"}
    assert store.created == []


@pytest.mark.parametrize("case", ["built_before", "keeps_members", "name_taken"])
async def test_a_chat_without_a_benchmark_makes_one_only_for_a_fresh_list(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A list that wrote a benchmark or keeps members needs that benchmark, and a new
    benchmark refuses a name the owner already uses."""
    pick = _task("ledger")
    store = _Store(monkeypatch, catalog=[pick], benchmark=_benchmark())
    store.errors["create_custom_benchmark"] = CustomBenchmarkConflict("taken")
    chat = _conversation()
    listing = _stored_list(
        chat,
        [pick],
        keep=[uuid4()] if case == "keeps_members" else (),
        result={"benchmark_id": str(uuid4())} if case == "built_before" else None,
    )

    answer, _ = await _build(store, chat, [listing], listing)

    reason = "name_taken" if case == "name_taken" else "deleted"
    assert (answer["status"], answer["reason"]) == ("refused", reason)
    assert chat.built_benchmark_id is None


def _written(
    chat: TaskQaSession,
    benchmark: CustomBenchmark,
    members: Iterable[UUID],
    **fields: Any,
) -> TaskQaProposal:
    """A list an earlier turn built into *benchmark*, leaving *members*."""
    return _stored_list(
        chat,
        [],
        fields=FIELDS | fields,
        result={
            "benchmark_id": str(benchmark.benchmark_id),
            "members": [str(task_id) for task_id in members],
            "picks": {},
            "fields_written": True,
        },
        status="built",
    )


async def test_a_build_writes_only_the_fields_its_list_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A field the list left as this chat last wrote it keeps the page's value."""
    benchmark = _benchmark(name="Renamed on page", description="Page text")
    pick = _task("ledger")
    store = _Store(monkeypatch, catalog=[pick], benchmark=benchmark)
    store.forks = {pick.task_id: _fork(pick)}
    chat = _conversation(benchmark.benchmark_id)
    earlier = _written(chat, benchmark, [])
    listing = _stored_list(chat, [pick], fields=FIELDS | {"description": "New text"})

    answer, _ = await _build(store, chat, [earlier, listing], listing)

    assert answer["status"] == "built"
    assert [(details.name, details.description) for details in store.updates] == [
        ("Renamed on page", "New text")
    ]


async def test_a_rename_to_a_name_the_owner_uses_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list renaming the benchmark checks the owner's live names first."""
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[_task("ledger")], benchmark=benchmark)
    chat = _conversation(benchmark.benchmark_id)
    earlier = _written(chat, benchmark, [])
    listing = _stored_list(chat, [_task("ledger")], fields=FIELDS | {"name": "Audits"})

    answer, _ = await _build(store, chat, [earlier, listing], listing, scalar=[uuid4()])

    assert answer == {"status": "refused", "reason": "name_taken", "name": "Audits"}
    assert store.orders == []


async def test_a_build_after_the_benchmark_was_archived_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark archived after its list was shown refuses that list's build."""
    pick = _task("ledger")
    benchmark = _benchmark(archived_at=datetime.now(UTC))
    store = _Store(monkeypatch, catalog=[pick], benchmark=benchmark)
    store.forks = {pick.task_id: _fork(pick)}
    chat = _conversation(benchmark.benchmark_id)
    listing = _stored_list(chat, [pick])

    answer, _ = await _build(store, chat, [listing], listing)

    assert (answer["status"], answer["reason"]) == ("refused", "archived")
    assert (store.writes(), listing.status) == (([], [], [], [], []), "proposed")


async def test_members_moved_on_the_page_conflict_until_a_list_settles_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member change made on the page since this chat's last write answers a conflict
    naming those members, and a list settling them builds and stores what it left."""
    benchmark = _benchmark()
    old, added = _fork(_task("old")), _fork(_task("added"))
    pick = _task("ledger")
    store = _Store(
        monkeypatch,
        catalog=[pick],
        members=[_member(old), _member(added)],
        benchmark=benchmark,
    )
    store.forks = {pick.task_id: _fork(pick)}
    chat = _conversation(benchmark.benchmark_id)
    earlier = _written(chat, benchmark, [old.task_id])
    unsettled = _stored_list(chat, [pick])

    conflict, _ = await _build(
        store,
        chat,
        [earlier, unsettled],
        unsettled,
        executes=[[_Named(added.task_id, added.qualified_name)]],
    )
    settling = _stored_list(chat, [pick], settles=conflict["member_digest"])
    unsettled.status = "replaced"
    answer, _ = await _build(store, chat, [earlier, unsettled, settling], settling)

    assert (conflict["status"], conflict["added"], conflict["removed"]) == (
        "conflict",
        [{"task_id": str(added.task_id), "name": added.qualified_name}],
        [],
    )
    assert answer["status"] == "built"
    assert settling.result["members"] == [str(store.forks[pick.task_id].task_id)]


@pytest.mark.parametrize("created", [True, False])
async def test_a_list_past_the_fork_limit_builds_one_chunk_without_ordering(
    monkeypatch: pytest.MonkeyPatch, created: bool
) -> None:
    """A chunk forks up to the limit and leaves the order to the last call; its fields
    count as written only when it made the benchmark."""
    monkeypatch.setattr(builder, "FORK_BATCH_LIMIT", 1)
    first, second = _task("first"), _task("second")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[first, second], benchmark=benchmark)
    store.forks = {first.task_id: _fork(first)}
    chat = _conversation(None if created else benchmark.benchmark_id)
    listing = _stored_list(chat, [first, second])

    answer, _ = await _build(store, chat, [listing], listing)

    assert (answer["status"], answer["remaining"], list(answer["added"])) == (
        "building",
        1,
        [str(first.task_id)],
    )
    assert store.orders == []
    assert listing.result["fields_written"] is created


@pytest.mark.parametrize("created", [True, False])
async def test_the_call_after_a_chunk_forks_the_rest_then_orders_and_finishes(
    monkeypatch: pytest.MonkeyPatch, created: bool
) -> None:
    """The next call on the same list keeps the chunk's fork, forks only the pick still
    to fork, orders both forks as listed and writes the fields, so the list is built."""
    monkeypatch.setattr(builder, "FORK_BATCH_LIMIT", 1)
    first, second = _task("first"), _task("second")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[first, second], benchmark=benchmark)
    store.forks = {task.task_id: _fork(task) for task in (first, second)}
    chat = _conversation(None if created else benchmark.benchmark_id)
    listing = _stored_list(chat, [first, second])
    forks = [store.forks[first.task_id].task_id, store.forks[second.task_id].task_id]

    chunk, _ = await _build(store, chat, [listing], listing)
    after_chunk = (listing.result["fields_written"], list(store.updates))
    answer, _ = await _build(store, chat, [listing], listing)

    assert (chunk["status"], list(chunk["added"])) == ("building", [str(first.task_id)])
    assert after_chunk == (created, [])
    assert (answer["status"], answer["remaining"], list(answer["added"])) == (
        "built",
        0,
        [str(second.task_id)],
    )
    assert len(store.created) == int(created)
    assert store.orders == [forks]
    # Review finding shown invalid: the finish writes the page's value for each field
    # the list left as this chat last wrote it, so with no earlier list the two match;
    # `test_a_build_writes_only_the_fields_its_list_changed` checks a changed one wins.
    assert store.updates == [BenchmarkFields(**FIELDS)]
    assert (listing.status, listing.result["fields_written"]) == ("built", True)
    assert listing.result["members"] == [str(task_id) for task_id in forks]
    assert listing.result["picks"] == {
        str(task.task_id): {
            "status": "added",
            "fork_id": str(store.forks[task.task_id].task_id),
        }
        for task in (first, second)
    }


async def test_a_new_benchmarks_board_is_marked_when_its_first_chunk_forks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No fork marked the new benchmark and no finish follows, so the build marks it."""
    monkeypatch.setattr(builder, "FORK_BATCH_LIMIT", 1)
    first, second = _task("first"), _task("second")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[first, second], benchmark=benchmark)
    store.refuse = {first.task_id}
    chat = _conversation()
    listing = _stored_list(chat, [first, second])

    answer, _ = await _build(store, chat, [listing], listing)

    assert (answer["status"], answer["added"]) == ("building", {})
    assert store.marked == [benchmark]


async def test_a_build_forks_into_its_benchmark_against_the_members_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forks go into the chat's benchmark, and the fork is told the members the build
    read, so a member change made meanwhile refuses it."""
    benchmark = _benchmark()
    held = _member(_fork(_task("held")))
    pick = _task("ledger")
    store = _Store(monkeypatch, catalog=[pick], members=[held], benchmark=benchmark)
    store.forks = {pick.task_id: _fork(pick)}
    chat = _conversation(benchmark.benchmark_id)
    earlier = _written(chat, benchmark, [held.task_id])
    listing = _stored_list(chat, [pick])

    answer, _ = await _build(store, chat, [earlier, listing], listing)

    assert answer["status"] == "built"
    assert store.fork_options == [
        {
            "benchmark_id": benchmark.benchmark_id,
            "expected_task_ids": [held.task_id],
            "within": None,
        }
    ]


async def test_a_refused_parent_is_dropped_and_the_rest_are_forked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parent the fork refuses is reported with its reason, and the others build."""
    refused, forked = _task("refused"), _task("forked")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[refused, forked], benchmark=benchmark)
    store.forks = {forked.task_id: _fork(forked)}
    store.refuse = {refused.task_id}
    chat = _conversation()
    listing = _stored_list(chat, [refused, forked])

    answer, _ = await _build(store, chat, [listing], listing)

    assert answer["refused"] == {
        str(refused.task_id): {
            "status": "refused",
            "detail": f"{refused.task_id} is not runnable",
        }
    }
    assert answer["added"] == {str(forked.task_id): store.forks[forked.task_id].task_id}
    assert store.orders == [[store.forks[forked.task_id].task_id]]


async def test_a_pick_that_left_the_catalog_names_only_an_admitted_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale pick names the version at the end of its chain only when a search could
    return that version."""
    current, replaced, hidden = _task("current"), _task("replaced"), _task("hidden")
    successor, private = _task("successor"), _task("private-edit")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[current, successor], benchmark=benchmark)
    store.forks = {current.task_id: _fork(current)}
    chat = _conversation()
    listing = _stored_list(chat, [current, replaced, hidden])
    chain = [
        _Chain(replaced.task_id, successor.task_id, successor.qualified_name),
        _Chain(hidden.task_id, private.task_id, private.qualified_name),
    ]

    answer, _ = await _build(store, chat, [listing], listing, executes=[chain])

    assert answer["stale"] == {
        str(replaced.task_id): {
            "status": "stale",
            "successor_id": successor.task_id,
            "successor": successor.qualified_name,
        },
        str(hidden.task_id): {
            "status": "stale",
            "successor_id": None,
            "successor": None,
        },
    }
    assert answer["status"] == "built"


async def test_a_pick_or_successor_that_cannot_run_is_neither_forked_nor_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A public pick that can no longer run is stale rather than forked, and a public
    successor that cannot run is not named, so a build adds only tasks that can run."""
    current, blocked, replaced = _task("current"), _task("blocked"), _task("replaced")
    successor = _task("successor")
    store = _Store(
        monkeypatch,
        catalog=[current],
        unadmitted=[blocked, successor],
        benchmark=_benchmark(),
    )
    store.forks = {task.task_id: _fork(task) for task in (current, blocked)}
    chat = _conversation()
    listing = _stored_list(chat, [current, blocked, replaced])
    chain = [_Chain(replaced.task_id, successor.task_id, successor.qualified_name)]

    answer, _ = await _build(store, chat, [listing], listing, executes=[chain])

    assert store.orders == [[store.forks[current.task_id].task_id]]
    assert answer["stale"] == {
        str(task.task_id): {"status": "stale", "successor_id": None, "successor": None}
        for task in (blocked, replaced)
    }


@pytest.mark.parametrize(
    "error, expected",
    [
        (MembersChanged("moved"), {"status": "conflict", "added": [], "removed": []}),
        (
            CustomBenchmarkConflict("archived"),
            {"status": "refused", "reason": "archived"},
        ),
    ],
)
async def test_a_fork_that_finds_the_benchmark_changed_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: dict[str, Any]
) -> None:
    """Members that changed while the fork ran answer a conflict, and a benchmark that
    stopped taking edits answers archived."""
    pick = _task("ledger")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[pick], benchmark=benchmark)
    store.errors["fork_for_user"] = error
    chat = _conversation(benchmark.benchmark_id)
    listing = _stored_list(chat, [pick])

    answer, _ = await _build(store, chat, [listing], listing)

    assert {key: answer[key] for key in expected} == expected
    assert (store.writes(), listing.status) == (([], [], [], [], []), "proposed")


async def test_a_new_build_benchmark_carries_the_policy_checked_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The builder asks the policy once for its new benchmark and first fork batch."""
    pick = _task("ledger")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[pick], benchmark=benchmark)
    store.forks = {pick.task_id: _fork(pick)}
    chat = _conversation()
    listing = _stored_list(chat, [pick])
    organization_id = uuid4()
    policy = AsyncMock(return_value=organization_id)

    with fork_admission_scope(policy):
        answer, _ = await _build(store, chat, [listing], listing)

    assert answer["status"] == "built"
    assert policy.await_count == 1
    assert store.organization_ids == [organization_id]
    assert store.fork_options == [
        {
            "benchmark_id": benchmark.benchmark_id,
            "expected_task_ids": [],
            "within": None,
            "organization_id": organization_id,
            "check_fork_policy": False,
        }
    ]


async def test_a_fork_refusal_consumes_the_prechecked_policy_for_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the first fork attempt reuses the target's policy decision; a parent
    ForkRefused retry asks the fork policy again as a new batch."""
    refused, forked = _task("refused"), _task("forked")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[refused, forked], benchmark=benchmark)
    store.forks = {forked.task_id: _fork(forked)}
    store.refuse = {refused.task_id}
    chat = _conversation()
    listing = _stored_list(chat, [refused, forked])
    organization_id = uuid4()
    policy = AsyncMock(return_value=organization_id)

    with fork_admission_scope(policy):
        answer, _ = await _build(store, chat, [listing], listing)

    assert answer["added"] == {str(forked.task_id): store.forks[forked.task_id].task_id}
    assert policy.await_count == 1
    assert store.fork_options == [
        {
            "benchmark_id": benchmark.benchmark_id,
            "expected_task_ids": [],
            "within": None,
            "organization_id": organization_id,
            "check_fork_policy": False,
        },
        {
            "benchmark_id": benchmark.benchmark_id,
            "expected_task_ids": [],
            "within": None,
        },
    ]


async def test_a_denied_fork_policy_rolls_back_the_new_target_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A policy refusal refuses the whole build once, undoing its new benchmark."""
    first, second = _task("first"), _task("second")
    store = _Store(monkeypatch, catalog=[first, second], benchmark=_benchmark())
    store.errors["fork_for_user"] = SpendRefused(
        CeilingDecision(
            allowed=False, estimated_usd=0.0, reason="billing setup required"
        )
    )
    chat = _conversation()
    listing = _stored_list(chat, [first, second])
    session = _Session(scalars=[[listing]])

    with pytest.raises(SpendRefused, match="billing setup required"):
        await _builder(session, chat).build_benchmark(
            {"list_id": str(listing.proposal_id)}
        )

    assert session.rolled_back is True
    assert (chat.built_benchmark_id, store.created) == (None, [])
    assert len(store.fork_options) == 1
    assert (store.orders, store.updates, store.events) == ([], [], [])


async def test_a_denied_fork_policy_answers_the_tool_call_with_402(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The builder broker answers a policy refusal as 402 without retrying parents."""
    pick = _task("ledger")
    store = _Store(monkeypatch, catalog=[pick], benchmark=_benchmark())
    store.errors["fork_for_user"] = SpendRefused(
        CeilingDecision(
            allowed=False, estimated_usd=0.0, reason="billing setup required"
        )
    )
    chat = _conversation()
    listing = _stored_list(chat, [pick])
    session = _Session(scalars=[[listing]])
    tools = _builder(session, chat)

    with pytest.raises(HTTPException) as refused:
        await tools.call("build_benchmark", {"list_id": str(listing.proposal_id)})

    assert refused.value.status_code == 402
    assert len(store.fork_options) == 1
    assert session.rolled_back is True


async def test_a_refused_fork_policy_is_not_asked_when_no_pick_can_be_forked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh list whose every pick is stale returns nothing_left without asking
    the fork policy or creating a benchmark."""
    pick = _task("stale")
    store = _Store(monkeypatch, catalog=[], benchmark=_benchmark())
    chat = _conversation()
    listing = _stored_list(chat, [pick])
    policy = AsyncMock(
        side_effect=SpendRefused(
            CeilingDecision(
                allowed=False, estimated_usd=0.0, reason="billing setup required"
            )
        )
    )
    session = _Session(scalars=[[listing]])

    with fork_admission_scope(policy):
        answer = await _builder(session, chat).call(
            "build_benchmark", {"list_id": str(listing.proposal_id)}
        )

    assert answer == {
        "status": "refused",
        "reason": "nothing_left",
        "picks": {
            str(pick.task_id): {
                "status": "stale",
                "successor_id": None,
                "successor": None,
            }
        },
    }
    assert policy.await_count == 0
    assert (session.rolled_back, chat.built_benchmark_id) == (True, None)
    assert (store.created, store.organization_ids) == ([], [])


async def test_a_stale_first_chunk_leaves_the_new_target_for_the_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale-only first chunk stays building without asking the policy or making
    the new benchmark; the next call asks once and carries the checked org."""
    monkeypatch.setattr(builder, "FORK_BATCH_LIMIT", 1)
    stale = _task("stale")
    eligible = _task("eligible")
    benchmark = _benchmark()
    store = _Store(monkeypatch, catalog=[eligible], benchmark=benchmark)
    store.forks = {eligible.task_id: _fork(eligible)}
    chat = _conversation()
    listing = _stored_list(chat, [stale, eligible])
    organization_id = uuid4()
    policy = AsyncMock(return_value=organization_id)

    with fork_admission_scope(policy):
        first, _ = await _build(store, chat, [listing], listing)
        after_first = (
            list(store.created),
            list(store.organization_ids),
            chat.built_benchmark_id,
            policy.await_count,
        )
        second, _ = await _build(store, chat, [listing], listing)

    assert (first["status"], first["remaining"], first["added"]) == (
        "building",
        1,
        {},
    )
    assert first["stale"] == {
        str(stale.task_id): {
            "status": "stale",
            "successor_id": None,
            "successor": None,
        }
    }
    assert after_first == ([], [], None, 0)
    assert second["status"] == "built"
    assert second["added"] == {
        str(eligible.task_id): store.forks[eligible.task_id].task_id
    }
    assert policy.await_count == 1
    assert store.created == [(BenchmarkFields(**FIELDS), False)]
    assert store.organization_ids == [organization_id]
    assert store.fork_options == [
        {
            "benchmark_id": benchmark.benchmark_id,
            "expected_task_ids": [],
            "within": None,
            "organization_id": organization_id,
            "check_fork_policy": False,
        }
    ]
    assert chat.built_benchmark_id == benchmark.benchmark_id


async def test_a_build_that_adds_and_keeps_nothing_is_undone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With every pick refused and no member kept there is nothing to order, so the
    call rolls back, chat included, and says why each pick was left out."""
    pick = _task("ledger")
    store = _Store(monkeypatch, catalog=[pick], benchmark=_benchmark())
    store.refuse = {pick.task_id}
    chat = _conversation()
    listing = _stored_list(chat, [pick])

    answer, session = await _build(store, chat, [listing], listing)

    assert (answer["reason"], answer["picks"][str(pick.task_id)]["status"]) == (
        "nothing_left",
        "refused",
    )
    assert (session.rolled_back, chat.built_benchmark_id) == (True, None)
    assert store.orders == []


@pytest.mark.parametrize(
    "failing, error, expected",
    [
        (
            "set_member_order",
            MembersChanged("moved"),
            {"status": "conflict", "added": [], "removed": []},
        ),
        (
            "update_custom_benchmark",
            CustomBenchmarkConflict("taken"),
            {"reason": "name_taken"},
        ),
    ],
)
async def test_a_finish_the_page_overtook_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    error: Exception,
    expected: dict[str, Any],
) -> None:
    """A member order the page changed first, or a name taken since, rolls back the
    whole call, forks and chat included, so a conflict names only what the page did."""
    pick = _task("ledger")
    store = _Store(monkeypatch, catalog=[pick], benchmark=_benchmark())
    store.forks = {pick.task_id: _fork(pick)}
    store.errors[failing] = error
    chat = _conversation()
    listing = _stored_list(chat, [pick])

    answer, session = await _build(store, chat, [listing], listing)

    assert {key: answer[key] for key in expected} == expected
    assert (session.rolled_back, store.members) == (True, {})
    assert (chat.built_benchmark_id, listing.status) == (None, "proposed")


@pytest.mark.parametrize(
    "case, state",
    [
        ("never_built", "none"),
        ("deleted", "deleted"),
        ("live", "live"),
        ("deleting", "archived"),
    ],
)
async def test_chat_state_says_what_became_of_the_benchmark(
    monkeypatch: pytest.MonkeyPatch, case: str, state: str
) -> None:
    """A chat that never built reports none, one whose benchmark is gone reports
    deleted, and a benchmark being deleted reports archived."""
    benchmark = _benchmark(
        deletion_started_at=datetime.now(UTC) if case == "deleting" else None
    )
    members = [_member(_fork(_task("one"))), _member(_fork(_task("two")))]
    _Store(monkeypatch, members=members, benchmark=benchmark)
    chat = _conversation(
        None if case in {"never_built", "deleted"} else benchmark.benchmark_id
    )
    lists = [] if case == "never_built" else [_written(chat, benchmark, [])]
    gets: dict[tuple[type, Any], Any] = {
        (CustomBenchmark, benchmark.benchmark_id): benchmark
    }

    answer = await _builder(_Session(scalars=[lists], gets=gets), chat).chat_state({})

    assert answer["benchmark"]["state"] == state
    if state in {"live", "archived"}:
        assert answer["benchmark"]["task_count"] == 2


async def test_chat_state_shows_each_pick_of_the_latest_list_with_its_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the latest list is shown, and a pick not yet built reads as queued."""
    _Store(monkeypatch)
    added, waiting = _task("added"), _task("waiting")
    chat = _conversation()
    older = _stored_list(chat, [_task("older")], status="replaced")
    latest = _stored_list(
        chat,
        [added, waiting],
        result={"picks": {str(added.task_id): {"status": "added", "fork_id": "f1"}}},
        status="building",
    )

    answer = await _builder(_Session(scalars=[[older, latest]]), chat).chat_state({})

    assert answer["list"]["list_id"] == latest.proposal_id
    assert [pick["status"] for pick in answer["list"]["picks"]] == ["added", "queued"]


# Review finding shown invalid: for a chat with a built benchmark the lock only adds a
# `FOR UPDATE` select, whose effect, holding off a concurrent writer, only a database
# can show (CLAUDE.md Tests 5); its SQL text would test the wording, not the lock.
async def test_a_build_locks_its_next_chunks_parents_and_their_fork_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock holds each next parent's identity and the fork name the owner gets."""
    pick = _task("ledger")
    chat = _conversation()
    listing = _stored_list(chat, [pick])
    _Store(monkeypatch)
    held: list[frozenset[tuple[str, str]]] = []

    async def names(
        _db: object, user: str, sources: list[tuple[UUID, str]]
    ) -> dict[UUID, str]:
        """The next free fork name for each source."""
        return {task_id: f"{name}-2" for task_id, name in sources}

    async def lock(_db: object, identities: frozenset[tuple[str, str]]) -> None:
        """Record the identities locked."""
        held.append(identities)

    monkeypatch.setattr(builder, "fork_names", names)
    monkeypatch.setattr(builder, "lock_task_identities", lock)
    session = _Session(
        executes=[
            [_ListRow(listing.changes, listing.result, listing.experiment)],
            [_Identity(pick.task_id, pick.org, pick.name)],
        ]
    )

    taken = await lock_built_benchmark(
        cast(AsyncSession, session),
        OWNER,
        cast(ObjectStorage, object()),
        chat,
        "build_benchmark",
        {"list_id": str(listing.proposal_id)},
    )

    assert taken is not None
    assert taken.identities == {("acme", "ledger"), (OWNER.user_id, "ledger-2")}
    assert held == [taken.identities]


@pytest.mark.parametrize(
    "name, args, expected",
    [
        ("show_picks", {}, None),
        ("build_benchmark", {"list_id": str(uuid4())}, frozenset()),
    ],
)
async def test_only_a_build_of_a_stored_list_locks_identities(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    args: dict[str, Any],
    expected: frozenset[Any] | None,
) -> None:
    """Another operation locks no task, and an unknown list locks none."""
    _Store(monkeypatch)
    session = _Session(executes=[[]])

    taken = await lock_built_benchmark(
        cast(AsyncSession, session),
        OWNER,
        cast(ObjectStorage, object()),
        _conversation(),
        name,
        args,
    )

    assert (taken if taken is None else taken.identities) == expected


async def test_a_build_lock_refuses_a_malformed_list_id() -> None:
    """A list id that is no UUID answers 422 before any lock is taken."""
    with pytest.raises(HTTPException) as refused:
        await lock_built_benchmark(
            cast(AsyncSession, _Session()),
            OWNER,
            cast(ObjectStorage, object()),
            _conversation(),
            "build_benchmark",
            {"list_id": "not-a-uuid"},
        )
    assert refused.value.status_code == 422


class _Reads(_Session):
    """A session that keeps each statement it is given as SQL and answers a member read
    only when that SQL names the benchmark and orders by member position."""

    def __init__(self, *, built: UUID | None = None, rows: Iterable[Any] = ()) -> None:
        """Answer the chat's benchmark read with *built*, a member read with *rows*."""
        super().__init__(scalar=[built])
        self.sql: list[str] = []
        self.members = list(rows)
        self.benchmark_id = built

    async def execute(self, statement: Any) -> _Result:
        """Keep the compiled statement, and answer it as the member read does."""
        # Review finding shown invalid: answering by the compiled SQL is the brief's
        # ruling on doubles, so a renamed table or column must fail here, not pass on
        # a canned answer; the failing assertion names the rows it did not get.
        text = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        self.sql.append(text)
        by_position = "ORDER BY custom_benchmark_tasks.ordinal" in text
        named = self.benchmark_id is not None and str(self.benchmark_id) in text
        return _Result(self.members if by_position and named else [])


async def test_a_chat_with_a_built_benchmark_locks_that_benchmark_row() -> None:
    """The chat's benchmark is read again FOR UPDATE, so a parallel build waits."""
    built = uuid4()
    session = _Reads(built=built)

    held = await lock_built_benchmark(
        cast(AsyncSession, session),
        OWNER,
        cast(ObjectStorage, object()),
        _conversation(),
        "show_picks",
        {},
    )

    assert held is None
    [statement] = session.sql
    assert "FOR UPDATE" in statement
    assert f"custom_benchmarks.benchmark_id = '{built}'" in statement


async def test_a_chat_with_no_built_benchmark_locks_no_benchmark_row() -> None:
    """With no benchmark built yet there is nothing to lock beyond the parents."""
    session = _Reads()

    await lock_built_benchmark(
        cast(AsyncSession, session),
        OWNER,
        cast(ObjectStorage, object()),
        _conversation(),
        "show_picks",
        {},
    )

    assert session.sql == []


async def test_live_members_are_read_per_benchmark_keyed_in_position_order() -> None:
    """Each member of the named benchmark is keyed by its task id, in member order."""
    benchmark_id = uuid4()
    first = _Member(uuid4(), "acme/first", None, 1)
    second = _Member(uuid4(), "acme/second", "sha256:" + "a" * 64, 2)
    session = _Reads(built=benchmark_id, rows=[first, second])

    live = await builder._member_rows(cast(AsyncSession, session), benchmark_id)

    assert list(live.items()) == [(first.task_id, first), (second.task_id, second)]
