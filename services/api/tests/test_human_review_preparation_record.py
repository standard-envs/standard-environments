"""Record human-review preparation with mocked transactions and scope locks."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest
from human_review_session_support import REVIEWER

from ge_api.services import human_review_preparation as preparation
from ge_api.services.human_review_access import HumanReviewConflict, _Scope


async def test_moved_inventory_refuses_after_lock_before_writing(monkeypatch):
    """Reauthorize and lock before checking inventory, then refuse changed runs."""
    group_id, task_id = uuid4(), uuid4()
    scope = _Scope(None, REVIEWER.user_id, "local", "owner:reviewer")
    family = ("org", "task")
    prepared = preparation._Prepared("before", "ready", [], [], False, 2)
    group, contract = object(), object()
    session = Mock(close=AsyncMock(), add=Mock(), flush=AsyncMock())
    tracker = Mock()
    tracker.attach_mock(session.close, "close")
    authorize = AsyncMock(return_value=(group, True))
    lock = AsyncMock()
    collection = AsyncMock(return_value=None)
    task_family = AsyncMock(return_value=family)
    inventory = AsyncMock(return_value=(scope, contract, [], "after"))
    for name, double in (
        ("authorize", authorize),
        ("lock", lock),
        ("collection", collection),
        ("task_family", task_family),
        ("inventory", inventory),
    ):
        tracker.attach_mock(double, name)
    monkeypatch.setattr(preparation, "_authorize", authorize)
    monkeypatch.setattr(preparation, "_lock_scope", lock)
    monkeypatch.setattr(preparation, "_collection", collection)
    monkeypatch.setattr(preparation, "_task_family", task_family)
    monkeypatch.setattr(preparation, "_inventory", inventory)
    with pytest.raises(HumanReviewConflict, match="membership changed"):
        await preparation._record_preparation(
            session, REVIEWER, group_id, task_id, scope, family, prepared
        )
    assert tracker.mock_calls == [
        call.close(),
        call.authorize(session, REVIEWER, group_id, task_id, write=True),
        call.lock(session, scope, family, REVIEWER),
        call.collection(session, scope, family),
        call.task_family(session, task_id),
        call.inventory(session, group, task_id),
    ]
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


class _RecordWorld:
    """One scope's mocked session and input-checking preparation collaborators."""

    _new_round: Mock
    HumanReviewSample: Mock
    _touch_review_events: AsyncMock
    _lock_scope: AsyncMock
    _inventory: AsyncMock
    _samples: AsyncMock

    def __init__(self, monkeypatch, latest=None, identity="fresh", samples=()):
        """Install collaborators that reject calls for another scope or task."""
        self.group_id, self.task_id = uuid4(), uuid4()
        self.scope = _Scope(None, REVIEWER.user_id, "local", "owner:reviewer")
        self.family = ("org", "task")
        self.group = object()
        self.task = SimpleNamespace(
            task_id=self.task_id,
            task_digest="source",
            review_snapshot={"digest": "contract"},
        )
        self.latest, self.identity = latest, identity
        self.sample_rows = dict(samples)
        self.session = Mock(
            close=AsyncMock(), flush=AsyncMock(), add=Mock(), add_all=Mock()
        )
        self.tracker = Mock()
        self.tracker.attach_mock(self.session.close, "close")
        self.tracker.attach_mock(self.session.flush, "flush")
        self.tracker.attach_mock(self.session.add, "add")
        self.tracker.attach_mock(self.session.add_all, "add_all")
        self.session.add_all.side_effect = lambda items: list(items)
        self.read_result = object()
        self.new_collection = SimpleNamespace(collection_id=uuid4(), state="ready")

        async def authorize(session, principal, group_id, task_id, *, write):
            """Return the group only for its editor and requested task."""
            assert (session, principal, group_id, task_id, write) == (
                self.session,
                REVIEWER,
                self.group_id,
                self.task_id,
                True,
            )
            return self.group, True

        async def lock(session, scope, family, principal):
            """Accept a lock only on this exact comparison, rechecked for the caller."""
            assert (session, scope, family, principal) == (
                self.session,
                self.scope,
                self.family,
                REVIEWER,
            )

        async def collection(session, scope, family):
            """Return only this comparison's latest round."""
            assert (session, scope, family) == (self.session, self.scope, self.family)
            return self.latest

        async def task_family(session, task_id):
            """Return the family for this exact requested task."""
            assert (session, task_id) == (self.session, self.task_id)
            return self.family

        async def inventory(session, group, task_id):
            """Return the inventory for this exact authorized group and task."""
            assert (session, group, task_id) == (self.session, self.group, self.task_id)
            return self.scope, self.task, [], self.identity

        async def samples_of(session, collection_id):
            """Return the samples belonging to the requested known round."""
            assert session is self.session and collection_id in self.sample_rows
            return self.sample_rows[collection_id]

        async def touch(session, scope, family):
            """Accept only an event for this exact comparison."""
            assert (session, scope, family) == (self.session, self.scope, self.family)

        async def read(session, principal, group_id, task_id):
            """Read only the current caller's entry group and task."""
            assert (session, principal, group_id, task_id) == (
                self.session,
                REVIEWER,
                self.group_id,
                self.task_id,
            )
            return self.read_result

        def new_round(scope, family, task, number, prepared):
            """Make a round only for this comparison and its current contract."""
            assert (scope, family, task) == (self.scope, self.family, self.task)
            assert number > 0 and isinstance(prepared, preparation._Prepared)
            self.new_collection.state = prepared.state
            return self.new_collection

        def sample(**fields):
            """Make a lightweight sample attached to the newly opened round."""
            assert fields["collection_id"] == self.new_collection.collection_id
            return SimpleNamespace(**fields)

        for name, function in (
            ("_authorize", authorize),
            ("_lock_scope", lock),
            ("_collection", collection),
            ("_task_family", task_family),
            ("_inventory", inventory),
            ("_samples", samples_of),
            ("_touch_review_events", touch),
            ("read_human_review", read),
            ("_new_round", new_round),
            ("HumanReviewSample", sample),
        ):
            double = (
                Mock(side_effect=function)
                if name in {"_new_round", "HumanReviewSample"}
                else AsyncMock(side_effect=function)
            )
            setattr(self, name, double)
            self.tracker.attach_mock(double, name)
            monkeypatch.setattr(preparation, name, double)

    async def record(self, prepared):
        """Run the record step and assert the returned internal receipt matches."""
        receipt = await preparation._record_preparation(
            self.session,
            REVIEWER,
            self.group_id,
            self.task_id,
            self.scope,
            self.family,
            prepared,
        )
        assert isinstance(receipt, preparation.HumanReviewPreparationReceipt)
        assert (
            receipt.scope_key,
            receipt.family,
            receipt.covered_owners,
            receipt.inventory_digest,
            receipt.owner_deployments,
        ) == (
            self.scope.key,
            self.family,
            prepared.covered_owners,
            prepared.identity,
            prepared.owner_deployments,
        )
        return receipt.read


def _member(trial_id):
    """Build one candidate's digest fields and frozen trial identity."""
    return {
        "trial_id": trial_id,
        "configuration_digest": "config",
        **{f"{kind}_digest": f"{kind}-digest" for kind in preparation._DOCUMENTS},
    }


async def test_new_ready_round_writes_samples_then_notifies(monkeypatch):
    """A first ready round freezes its two samples before notifying its scope."""
    world = _RecordWorld(monkeypatch)
    members = [_member(uuid4()), _member(uuid4())]
    world.sample_rows[world.new_collection.collection_id] = []
    prepared = preparation._Prepared(
        "fresh", "ready", members, [{"state": "eligible"}], False, 2
    )
    assert await world.record(prepared) is world.read_result
    world._new_round.assert_called_once_with(
        world.scope, world.family, world.task, 1, prepared
    )
    world.session.add.assert_called_once_with(world.new_collection)
    assert world.HumanReviewSample.call_count == 2
    assert [item.kwargs for item in world.HumanReviewSample.call_args_list] == [
        {"collection_id": world.new_collection.collection_id, **member}
        for member in members
    ]
    assert world.session.flush.await_count == 2
    calls = world.tracker.mock_calls
    assert calls.index(
        call._lock_scope(world.session, world.scope, world.family, REVIEWER)
    ) < calls.index(call._inventory(world.session, world.group, world.task_id))
    flushes = [index for index, item in enumerate(calls) if item == call.flush()]
    assert len(flushes) == 2
    assert (
        flushes[-1]
        < calls.index(
            call._touch_review_events(world.session, world.scope, world.family)
        )
        < calls.index(
            call.read_human_review(
                world.session, REVIEWER, world.group_id, world.task_id
            )
        )
    )


async def test_ready_round_with_changed_membership_opens_next_round(monkeypatch):
    """New eligible trials create a new round without rewriting frozen samples."""
    old_id, old_trial, new_trial = uuid4(), uuid4(), uuid4()
    latest = SimpleNamespace(
        collection_id=old_id,
        round_number=4,
        state="ready",
        inventory_digest="older",
        artifacts_pending=True,
        coverage=[],
        intended_count=1,
        updated_at=None,
    )
    world = _RecordWorld(
        monkeypatch, latest, samples=[(old_id, [SimpleNamespace(trial_id=old_trial)])]
    )
    world.sample_rows[world.new_collection.collection_id] = []
    prepared = preparation._Prepared(
        "fresh", "ready", [_member(new_trial)], [], False, 1
    )
    assert await world.record(prepared) is world.read_result
    world._new_round.assert_called_once_with(
        world.scope, world.family, world.task, 5, prepared
    )
    assert latest.artifacts_pending is False and latest.updated_at is not None
    world.session.add.assert_called_once_with(world.new_collection)
    world._touch_review_events.assert_awaited_once_with(
        world.session, world.scope, world.family
    )


async def test_ready_round_updates_only_moving_fields(monkeypatch):
    """A matching membership preserves frozen contract fields and samples."""
    collection_id, trial_id = uuid4(), uuid4()
    latest = SimpleNamespace(
        collection_id=collection_id,
        round_number=1,
        state="ready",
        inventory_digest="old",
        artifacts_pending=False,
        coverage=[],
        intended_count=1,
        contract_digest="frozen",
        renderer_policy_version="html-revision-passive-v1",
        updated_at=None,
    )
    world = _RecordWorld(
        monkeypatch,
        latest,
        samples=[(collection_id, [SimpleNamespace(trial_id=trial_id)])],
    )
    prepared = preparation._Prepared(
        "fresh", "ready", [_member(trial_id)], [{"state": "running"}], True, 3
    )
    assert await world.record(prepared) is world.read_result
    assert (
        latest.inventory_digest,
        latest.coverage,
        latest.artifacts_pending,
        latest.intended_count,
    ) == ("fresh", [{"state": "running"}], True, 3)
    assert latest.contract_digest == "frozen" and latest.updated_at is not None
    assert latest.renderer_policy_version == "html-revision-passive-v1"
    world._new_round.assert_not_called()
    world.session.add_all.assert_not_called()
    world._touch_review_events.assert_awaited_once_with(
        world.session, world.scope, world.family
    )


async def test_working_round_updates_contract_and_pending_noop_does_not_notify(
    monkeypatch,
):
    """A non-ready round moves its contract; unchanged pending data writes nothing."""
    latest = SimpleNamespace(
        collection_id=uuid4(),
        state="collecting_runs",
        renderer_policy_version="html-revision-passive-v1",
        inventory_digest="old",
        artifacts_pending=False,
        coverage=[],
        intended_count=0,
        task_id=None,
        membership_digest="old",
        contract_digest="old",
        contract_snapshot={},
        task_digest="old",
        updated_at=None,
    )
    world = _RecordWorld(monkeypatch, latest)
    prepared = preparation._Prepared(
        "fresh", "waiting_for_artifacts", [], [{"state": "waiting"}], True, 2
    )
    assert await world.record(prepared) is world.read_result
    assert (
        latest.state,
        latest.contract_digest,
        latest.task_digest,
        latest.task_id,
    ) == ("waiting_for_artifacts", "contract", "source", world.task_id)
    assert (
        latest.inventory_digest,
        latest.coverage,
        latest.artifacts_pending,
        latest.intended_count,
    ) == ("fresh", [{"state": "waiting"}], True, 2)
    assert latest.membership_digest == preparation._membership([])
    assert latest.renderer_policy_version == "html-revision-passive-v2"
    world._touch_review_events.assert_awaited_once_with(
        world.session, world.scope, world.family
    )
    world.session.flush.reset_mock()
    world._touch_review_events.reset_mock()
    assert await world.record(prepared) is world.read_result
    world.session.flush.assert_not_awaited()
    world._touch_review_events.assert_not_awaited()


async def test_working_round_finalized_with_current_renderer_policy(monkeypatch):
    """A v1 working round records v2 when its prepared documents become ready."""
    collection_id = uuid4()
    latest = SimpleNamespace(
        collection_id=collection_id,
        state="waiting_for_artifacts",
        renderer_policy_version="html-revision-passive-v1",
        inventory_digest="old",
        artifacts_pending=True,
        coverage=[],
        intended_count=2,
        task_id=None,
        membership_digest="old",
        contract_digest="old",
        contract_snapshot={},
        task_digest="old",
        updated_at=None,
    )
    world = _RecordWorld(monkeypatch, latest, samples=[(collection_id, [])])
    monkeypatch.setattr(
        preparation, "HumanReviewSample", Mock(side_effect=SimpleNamespace)
    )
    prepared = preparation._Prepared(
        "fresh", "ready", [_member(uuid4()), _member(uuid4())], [], False, 2
    )

    assert await world.record(prepared) is world.read_result
    assert latest.state == "ready"
    assert latest.renderer_policy_version == "html-revision-passive-v2"
    assert world.session.add_all.call_count == 1


async def test_preparation_selects_ready_waiting_running_and_refused_states(
    monkeypatch,
):
    """State precedence follows eligible runs, pending artifacts and running slots."""
    from sqlalchemy.sql import operators, visitors
    from sqlalchemy.sql.elements import BinaryExpression

    group_id, task_id = uuid4(), uuid4()
    scope = _Scope(None, REVIEWER.user_id, "local", "owner:reviewer")
    family, group, contract, storage = ("org", "task"), object(), object(), Mock()
    original, lane, secrets = Mock(), AsyncMock(), Mock()
    final_a = SimpleNamespace(
        group=SimpleNamespace(group_id=group_id),
        task=SimpleNamespace(task_id=task_id),
        job=SimpleNamespace(job_id=uuid4(), deployment="local"),
        slot=SimpleNamespace(slot_id=uuid4()),
        final=True,
    )
    final_b = SimpleNamespace(
        group=SimpleNamespace(group_id=group_id),
        task=SimpleNamespace(task_id=task_id),
        job=SimpleNamespace(job_id=uuid4(), deployment="local"),
        slot=SimpleNamespace(slot_id=uuid4()),
        final=True,
    )
    running = SimpleNamespace(
        group=SimpleNamespace(group_id=group_id),
        task=SimpleNamespace(task_id=task_id),
        job=SimpleNamespace(job_id=uuid4(), deployment="local"),
        slot=SimpleNamespace(slot_id=uuid4()),
        final=False,
    )
    rows = [final_a, final_b, running]
    trial = SimpleNamespace(trial_id=uuid4())
    session = AsyncMock()
    choices = SimpleNamespace(cohort=None)

    async def scalars(statement):
        """Return trials only when the query selects exactly the final jobs."""
        expected = {row.job.job_id for row in rows if row.final}
        filters = [
            node
            for node in visitors.iterate(statement)
            if isinstance(node, BinaryExpression)
            and getattr(node.left, "name", None) == "job_id"
            and getattr(node, "operator", None) is operators.in_op
        ]
        assert len(filters) == 1 and set(filters[0].right.value) == expected
        return [trial]

    session.scalars = AsyncMock(side_effect=scalars)
    authorize = AsyncMock(return_value=(group, True))
    task_family = AsyncMock(return_value=family)
    inventory = AsyncMock(
        side_effect=lambda received_session, received_group, received_task: (
            (scope, contract, list(rows), "identity")
            if (received_session, received_group, received_task)
            == (session, group, task_id)
            else pytest.fail("wrong inventory input")
        )
    )
    collection = AsyncMock(return_value=None)
    revisions = {task_id: "revision"}
    newest = Mock(
        side_effect=lambda received_rows: (
            revisions if received_rows == rows else pytest.fail("wrong revision input")
        )
    )
    intended = Mock(
        side_effect=lambda received_rows: (
            3 if received_rows == rows else pytest.fail("wrong intended input")
        )
    )
    monkeypatch.setattr(preparation, "_authorize", authorize)
    monkeypatch.setattr(preparation, "_task_family", task_family)
    monkeypatch.setattr(preparation, "_inventory", inventory)
    monkeypatch.setattr(preparation, "_collection", collection)
    monkeypatch.setattr(preparation, "_newest_revisions", newest)
    monkeypatch.setattr(preparation, "_intended", intended)
    monkeypatch.setattr(preparation, "_final", lambda row: row.final)
    monkeypatch.setattr(
        preparation, "_render_routes", AsyncMock(return_value=frozenset())
    )

    async def cohort(
        received_session,
        principal,
        received_contract,
        final,
        trials,
        received_storage,
        **kwargs,
    ):
        """Prepare only the requested final runs and forwarded storage options."""
        assert (received_session, principal, received_contract, received_storage) == (
            session,
            REVIEWER,
            contract,
            storage,
        )
        assert final == [row for row in rows if row.final] and trials == [trial]
        assert kwargs == {
            "revisions": revisions,
            "original_storage": original,
            "lane_output_storage": lane,
            "secrets": secrets,
        }
        if isinstance(choices.cohort, Exception):
            raise choices.cohort
        eligible, coverage, waiting = choices.cohort
        return list(eligible), list(coverage), waiting

    cohort_mock = AsyncMock(side_effect=cohort)
    record = AsyncMock(return_value="read-result")
    monkeypatch.setattr(preparation, "_prepare_cohort", cohort_mock)
    monkeypatch.setattr(preparation, "_record_preparation", record)
    first, second = _member(uuid4()), _member(uuid4())
    cases = [
        (([first, second], [{"state": "eligible"}], True), True, "ready"),
        (([], [], True), True, "waiting_for_artifacts"),
        (([], [], False), True, "collecting_runs"),
        (([], [], False), False, "insufficient_eligible_outputs"),
        (
            preparation._CohortRefused("mismatch"),
            False,
            "insufficient_eligible_outputs",
        ),
    ]
    for outcome, include_running, expected_state in cases:
        rows[:] = [final_a, final_b] + ([running] if include_running else [])
        choices.cohort = outcome
        record.reset_mock()
        assert (
            await preparation._prepare_human_review(
                session,
                REVIEWER,
                group_id,
                task_id,
                storage,
                original_storage=original,
                lane_output_storage=lane,
                secrets=secrets,
            )
            == "read-result"
        )
        assert record.await_args is not None
        args = record.await_args.args
        assert args[:6] == (session, REVIEWER, group_id, task_id, scope, family)
        prepared = args[6]
        assert (
            prepared.identity,
            prepared.state,
            prepared.intended,
            prepared.covered_owners,
            prepared.owner_deployments,
        ) == (
            "identity",
            expected_state,
            3,
            frozenset({(group_id, task_id)}),
            {(group_id, task_id): frozenset({"local"})},
        )
        if isinstance(outcome, Exception):
            assert prepared.eligible == [] and prepared.waiting is False
            assert prepared.coverage == [
                {
                    "slot_id": str(row.slot.slot_id),
                    "state": "unavailable",
                    "reason": "mismatch",
                }
                for row in rows
            ]
        else:
            assert isinstance(outcome, tuple)
            assert prepared.eligible == outcome[0] and prepared.waiting == outcome[2]
            expected_coverage = list(outcome[1]) + (
                [{"slot_id": str(running.slot.slot_id), "state": "running"}]
                if include_running
                else []
            )
            assert prepared.coverage == expected_coverage
    authorize.assert_awaited_with(session, REVIEWER, group_id, task_id, write=True)
    task_family.assert_awaited_with(session, task_id)
    collection.assert_awaited_with(session, scope, family)


async def test_preparation_skips_empty_or_unchanged_inventory(monkeypatch):
    """A settled identity and an empty scope read without rendering or writing."""
    group_id, task_id = uuid4(), uuid4()
    scope = _Scope(None, REVIEWER.user_id, "local", "owner:reviewer")
    session, group, contract, storage = (
        AsyncMock(),
        object(),
        object(),
        Mock(),
    )
    family = ("org", "task")
    inventory = AsyncMock(return_value=(scope, contract, [], "identity"))
    latest = SimpleNamespace(inventory_digest="identity", artifacts_pending=False)
    collection = AsyncMock(return_value=None)
    unchanged = Mock()
    read = AsyncMock(return_value=unchanged)
    record = AsyncMock()
    cohort = AsyncMock()
    authorize = AsyncMock(return_value=(group, True))
    task_family = AsyncMock(return_value=family)
    monkeypatch.setattr(preparation, "_authorize", authorize)
    monkeypatch.setattr(preparation, "_task_family", task_family)
    monkeypatch.setattr(preparation, "_inventory", inventory)
    monkeypatch.setattr(preparation, "_collection", collection)
    monkeypatch.setattr(preparation, "read_human_review", read)
    monkeypatch.setattr(preparation, "_record_preparation", record)
    monkeypatch.setattr(preparation, "_prepare_cohort", cohort)
    monkeypatch.setattr(
        preparation, "_render_routes", AsyncMock(return_value=frozenset())
    )
    lock = AsyncMock()
    monkeypatch.setattr(preparation, "_lock_scope", lock)
    empty_receipt = await preparation._prepare_human_review(
        session, REVIEWER, group_id, task_id, storage
    )
    assert empty_receipt == preparation.HumanReviewPreparationReceipt(
        read=unchanged,
        scope_key=scope.key,
        family=family,
        covered_owners=frozenset(),
        inventory_digest="identity",
        owner_deployments={},
    )
    row = SimpleNamespace(
        group=SimpleNamespace(group_id=group_id),
        task=SimpleNamespace(task_id=task_id),
        job=SimpleNamespace(deployment="local"),
    )
    inventory.return_value = (scope, contract, [row], "identity")
    collection.return_value = latest
    unchanged_receipt = await preparation._prepare_human_review(
        session, REVIEWER, group_id, task_id, storage
    )
    assert unchanged_receipt == preparation.HumanReviewPreparationReceipt(
        read=unchanged,
        scope_key=scope.key,
        family=family,
        covered_owners=frozenset({(group_id, task_id)}),
        inventory_digest="identity",
        owner_deployments={(group_id, task_id): frozenset({"local"})},
    )
    read.assert_awaited_with(session, REVIEWER, group_id, task_id)
    authorize.assert_awaited_with(session, REVIEWER, group_id, task_id, write=True)
    task_family.assert_awaited_with(session, task_id)
    inventory.assert_awaited_with(session, group, task_id)
    collection.assert_awaited_with(session, scope, family)
    session.scalars.assert_not_awaited()
    cohort.assert_not_awaited()
    record.assert_not_awaited()
    assert lock.await_count == 2


def test_round_fields_and_membership_identity(monkeypatch):
    """A round captures its contract and membership independent of candidate order."""
    task_id, first_id, second_id = uuid4(), uuid4(), uuid4()
    scope = _Scope(None, "owner", "local", "owner:key")
    task = Mock(
        task_id=task_id,
        task_digest="source",
        review_snapshot={"digest": "contract", "executed_task_digest": "draft"},
    )
    first, second = _member(first_id), _member(second_id)
    prepared = preparation._Prepared(
        "inventory", "ready", [first, second], [{"state": "eligible"}], False, 3
    )
    reordered = preparation._membership([second, first])
    assert preparation._membership([first, second]) == reordered
    changed = {**first, "revised_digest": "changed"}
    assert preparation._membership([changed, second]) != reordered
    factory = Mock(side_effect=lambda **fields: SimpleNamespace(**fields))
    monkeypatch.setattr(preparation, "HumanReviewCollection", factory)
    result = preparation._new_round(scope, ("org", "task"), task, 7, prepared)
    assert (
        result.scope_key,
        result.owner_id,
        result.custom_benchmark_id,
        result.task_org,
        result.task_name,
        result.round_number,
    ) == ("owner:key", "owner", None, "org", "task", 7)
    assert (
        result.task_id,
        result.state,
        result.contract_digest,
        result.contract_snapshot,
        result.task_digest,
    ) == (task_id, "ready", "contract", task.review_snapshot, "draft")
    assert (
        result.membership_digest,
        result.inventory_digest,
        result.artifacts_pending,
        result.intended_count,
        result.coverage,
    ) == (reordered, "inventory", False, 3, [{"state": "eligible"}])
    latest = Mock(inventory_digest="inventory", artifacts_pending=False)
    assert preparation._unchanged(latest, "inventory") is True
    latest.artifacts_pending = True
    assert preparation._unchanged(latest, "inventory") is False
    assert preparation._unchanged(latest, "different") is False
    assert preparation._unchanged(None, "inventory") is False


async def test_prepare_commits_success_and_rolls_back_errors(monkeypatch):
    """Public and receipt entry points commit success and roll back failures."""
    group_id, task_id = uuid4(), uuid4()
    session = Mock(commit=AsyncMock(), rollback=AsyncMock())
    storage, original, lane, secrets = Mock(), Mock(), AsyncMock(), Mock()
    result = Mock()
    receipt = preparation.HumanReviewPreparationReceipt(
        read=result,
        scope_key="owner:reviewer:deployment:local",
        family=("org", "task"),
        covered_owners=frozenset({(group_id, task_id)}),
        inventory_digest="identity",
        owner_deployments={(group_id, task_id): frozenset({"local"})},
    )
    inner = AsyncMock(return_value=receipt)
    fence = AsyncMock()
    monkeypatch.setattr(preparation, "fence_preparation", fence)
    monkeypatch.setattr(preparation, "_prepare_human_review", inner)
    assert (
        await preparation.prepare_human_review(
            session,
            REVIEWER,
            group_id,
            task_id,
            storage,
            original_storage=original,
            lane_output_storage=lane,
            secrets=secrets,
        )
        is result
    )
    assert (
        await preparation.prepare_human_review_with_receipt(
            session,
            REVIEWER,
            group_id,
            task_id,
            storage,
            original_storage=original,
            lane_output_storage=lane,
            secrets=secrets,
        )
        == receipt
    )
    assert inner.await_count == 2
    assert fence.await_count == 2
    fence.assert_awaited_with(session, group_id, task_id, receipt)
    inner.assert_awaited_with(
        session,
        REVIEWER,
        group_id,
        task_id,
        storage,
        original_storage=original,
        lane_output_storage=lane,
        secrets=secrets,
    )
    assert session.commit.await_count == 2
    session.rollback.assert_not_awaited()
    inner.side_effect = RuntimeError("failed")
    with pytest.raises(RuntimeError, match="failed"):
        await preparation.prepare_human_review(
            session, REVIEWER, group_id, task_id, storage
        )
    session.rollback.assert_awaited_once()
    assert session.commit.await_count == 2


async def test_settled_round_is_read_without_writes(monkeypatch):
    """A matching settled inventory causes no sample, event or round write."""
    collection_id = uuid4()
    latest = SimpleNamespace(
        collection_id=collection_id,
        state="collecting_runs",
        inventory_digest="fresh",
        artifacts_pending=False,
        coverage=[],
        intended_count=2,
        task_id=None,
        membership_digest="old",
        contract_digest="old",
        contract_snapshot={},
        task_digest="old",
        updated_at=None,
    )
    world = _RecordWorld(monkeypatch, latest, samples=[(collection_id, [])])
    prepared = preparation._Prepared("fresh", "ready", [], [], False, 2)
    assert await world.record(prepared) is world.read_result
    world._lock_scope.assert_awaited_once_with(
        world.session, world.scope, world.family, REVIEWER
    )
    world._samples.assert_not_awaited()
    world._new_round.assert_not_called()
    world.session.add.assert_not_called()
    world.session.flush.assert_not_awaited()
    world._touch_review_events.assert_not_awaited()


async def test_equal_digest_with_different_scope_or_family_refuses_before_writing(
    monkeypatch,
):
    """Equal inventory digest in a moved scope, family, owner set, or deployment
    raises HumanReviewConflict before any round write."""
    group_id, task_id = uuid4(), uuid4()
    benchmark_id = uuid4()
    private_scope = _Scope(
        benchmark_id,
        REVIEWER.user_id,
        "prod",
        f"benchmark:{benchmark_id}:owner:{REVIEWER.user_id}:deployment:prod",
    )
    shared_scope = _Scope(
        benchmark_id, None, "prod", f"benchmark:{benchmark_id}:deployment:prod"
    )
    family = ("org", "task")
    other_family = ("org", "other-task")
    row_prod = SimpleNamespace(
        group=SimpleNamespace(group_id=group_id),
        task=SimpleNamespace(task_id=task_id),
        job=SimpleNamespace(deployment="prod"),
    )
    row_other_dep = SimpleNamespace(
        group=SimpleNamespace(group_id=group_id),
        task=SimpleNamespace(task_id=task_id),
        job=SimpleNamespace(deployment="staging"),
    )
    prepared = preparation._Prepared(
        "same-digest",
        "ready",
        [],
        [],
        False,
        2,
        frozenset({(group_id, task_id)}),
        {(group_id, task_id): frozenset({"prod"})},
    )
    cases = [
        (shared_scope, family, [row_prod]),
        (private_scope, other_family, [row_prod]),
        (private_scope, family, []),
        (private_scope, family, [row_other_dep]),
    ]
    for returned_scope, returned_family, returned_rows in cases:
        session = Mock(close=AsyncMock(), add=Mock(), flush=AsyncMock())
        monkeypatch.setattr(
            preparation, "_authorize", AsyncMock(return_value=(object(), True))
        )
        monkeypatch.setattr(preparation, "_lock_scope", AsyncMock())
        monkeypatch.setattr(preparation, "_collection", AsyncMock(return_value=None))
        monkeypatch.setattr(
            preparation, "_task_family", AsyncMock(return_value=returned_family)
        )
        monkeypatch.setattr(
            preparation,
            "_inventory",
            AsyncMock(
                return_value=(returned_scope, object(), returned_rows, "same-digest")
            ),
        )
        touch = AsyncMock()
        monkeypatch.setattr(preparation, "_touch_review_events", touch)
        with pytest.raises(HumanReviewConflict, match="membership changed"):
            await preparation._record_preparation(
                session,
                REVIEWER,
                group_id,
                task_id,
                private_scope,
                family,
                prepared,
            )
        session.add.assert_not_called()
        session.flush.assert_not_awaited()
        touch.assert_not_awaited()


@pytest.mark.parametrize("retag", [True, False, "predecessor"])
async def test_route_generation_checked_before_first_write(monkeypatch, retag):
    """A job moving away and back while rendering invalidates even an equal digest."""
    world = _RecordWorld(monkeypatch)
    world.scope = _Scope(
        None, REVIEWER.user_id, "local", f"owner:{REVIEWER.user_id}:deployment:local"
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        deployment="local",
        review_route_token=None,
        status=preparation.RunStatus.SUCCEEDED,
    )
    row = SimpleNamespace(
        group=SimpleNamespace(group_id=world.group_id, target_count=1),
        task=world.task,
        slot=SimpleNamespace(slot_id=uuid4()),
        current_execution=SimpleNamespace(job_id=job.job_id, attempt_number=1),
        job=job,
    )

    predecessor = SimpleNamespace(
        job_id=uuid4(), deployment="archive", review_route_token=None
    )

    async def routes(session, owners):
        """Read the current execution generation, independently of the rendered copy."""
        owner = (world.group_id, world.task_id)
        assert owners == {owner}
        return frozenset(
            {
                preparation.ReviewRoute(
                    owner,
                    job.job_id,
                    job.deployment,
                    job.review_route_token,
                    row.slot.slot_id,
                    1,
                    True,
                ),
                preparation.ReviewRoute(
                    owner,
                    predecessor.job_id,
                    predecessor.deployment,
                    predecessor.review_route_token,
                    row.slot.slot_id,
                    0,
                    False,
                ),
            }
        )

    monkeypatch.setattr(preparation, "review_routes", routes)
    world.session.scalars = AsyncMock(return_value=[])
    world._inventory.side_effect = None
    world._inventory.return_value = (world.scope, world.task, [row], world.identity)
    monkeypatch.setattr(preparation, "_newest_revisions", Mock(return_value={}))

    async def render(*args, **kwargs):
        """Rotate generations on actual deployment moves as the capture trigger does."""
        if retag:
            moved = predecessor if retag == "predecessor" else job
            for deployment in ("staging", moved.deployment):
                moved.deployment = deployment
                moved.review_route_token = uuid4()
        return [], [{"slot_id": str(row.slot.slot_id), "state": "unavailable"}], False

    monkeypatch.setattr(preparation, "_prepare_cohort", render)
    attempt = preparation._prepare_human_review(
        world.session, REVIEWER, world.group_id, world.task_id, Mock()
    )
    if retag:
        with pytest.raises(HumanReviewConflict, match="membership changed"):
            await attempt
        world.session.add.assert_not_called()
        world.session.flush.assert_not_awaited()
        world._touch_review_events.assert_not_awaited()
    else:
        receipt = await attempt
        assert receipt.read is world.read_result
        assert receipt.owner_deployments == {
            (world.group_id, world.task_id): frozenset({"local", "archive"})
        }
        world.session.add.assert_called_once_with(world.new_collection)
