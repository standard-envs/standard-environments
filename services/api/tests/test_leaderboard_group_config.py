"""Saved comparison settings use visible choices and reject stale writes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.schemas import (
    LeaderboardComparisonGroup,
    LeaderboardGroupsRead,
    LeaderboardGroupsWrite,
    LeaderboardGroupTaskChoice,
)
from ge_api.services import leaderboard_groups as subject
from ge_api.services import live_changes
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
)
from ge_api.services.group_owners import GroupOwner

GROUP = UUID("00000000-0000-0000-0000-000000000001")
TASK = UUID("00000000-0000-0000-0000-000000000002")
BENCHMARK = UUID("00000000-0000-0000-0000-000000000003")
OTHER_BENCHMARK = UUID("00000000-0000-0000-0000-000000000004")


def group(group_id: UUID, name: str, *, unavailable: bool = False):
    """A comparison over a visible family, or a redacted saved group."""
    return LeaderboardComparisonGroup(
        group_id=group_id,
        name=name,
        unavailable=unavailable,
        task_ids=[] if unavailable else [TASK],
        harness_versions={} if unavailable else {"codex": ["1.0"]},
    )


def definition(group_id: UUID, name: str):
    """A stored definition with the production JSON shape."""
    return {
        "group_id": str(group_id),
        "name": name,
        "legacy": False,
        "unavailable": False,
        "task_ids": [str(TASK)],
        "run_group_ids": None,
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0"]},
        "task_versions": "combine",
        "harnesses": "combine",
        "harness_version_mode": "combine",
        "task_families": {str(TASK): ["org", "task"]},
    }


def row(group_id: UUID, name: str, position: int, owner: UUID = BENCHMARK):
    """A fake saved row with the fields the group writer reads and changes."""
    return SimpleNamespace(
        group_id=group_id,
        custom_benchmark_id=owner,
        position=position,
        definition=definition(group_id, name),
    )


class GroupSession:
    """Keep saved rows in memory and answer the writer's owner-filtered query."""

    def __init__(self, rows):
        """Start with independent rows for this benchmark and other owners."""
        self.rows = list(rows)
        self.flushed = False

    async def scalars(self, statement):
        """Return only rows whose benchmark matches the query's bound owner."""
        assert statement.column_descriptions[0]["entity"] is subject.LeaderboardGroup
        if not statement._where_criteria:
            return list(self.rows)
        assert len(statement._where_criteria) == 1
        condition = statement._where_criteria[0]
        if condition.compare(sa.true()):
            return list(self.rows)
        assert isinstance(condition, sa.sql.elements.BinaryExpression)
        assert condition.left.key == "custom_benchmark_id"
        assert condition.left.table.name == "leaderboard_groups"
        assert condition.operator is sa.sql.operators.eq
        owner = condition.right.value
        return [saved for saved in self.rows if saved.custom_benchmark_id == owner]

    def add(self, saved):
        """Add the row the real writer created for this owner."""
        self.rows.append(saved)

    async def delete(self, saved):
        """Delete exactly the row the real writer selected."""
        self.rows.remove(saved)

    async def flush(self):
        """Publish the pending in-memory changes to the subsequent read."""
        self.flushed = True


@pytest.fixture
def writer(monkeypatch):
    """Provide a fake store whose reads and notifications check their context."""
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK, updated_at=None)
    principal = object()
    state = SimpleNamespace(session=None, current=None, hidden={}, notices=[])

    def new_row(owner, group_id, position, saved_definition):
        """Make a fake row instead of an ORM row, retaining its owner."""
        return SimpleNamespace(
            group_id=group_id,
            custom_benchmark_id=owner.benchmark_id,
            position=position,
            definition=saved_definition,
        )

    async def read(session, actual_benchmark, actual_principal):
        """Read the viewer's choices before and after a save."""
        assert session is state.session
        assert actual_benchmark is benchmark
        assert actual_principal is principal
        if not session.flushed:
            return state.current
        visible = [
            saved for saved in session.rows if saved.custom_benchmark_id == BENCHMARK
        ]
        groups = [
            state.hidden[saved.group_id]
            if saved.group_id in state.hidden
            else LeaderboardComparisonGroup.model_validate(saved.definition)
            for saved in sorted(visible, key=lambda saved: saved.position)
        ]
        return state.current.model_copy(update={"groups": groups, "version": "after"})

    async def notice(session, benchmark_id, *, benchmark):
        """Record only notices sent for this stored benchmark."""
        assert session is state.session
        assert benchmark_id == BENCHMARK
        assert benchmark is state.benchmark
        state.notices.append(benchmark_id)

    monkeypatch.setattr(GroupOwner, "row", new_row)
    monkeypatch.setattr(subject, "read_groups", read)
    monkeypatch.setattr(live_changes, "notify_comparison_definition", notice)
    state.benchmark = benchmark
    state.principal = principal
    return state


def current(*groups):
    """An editor snapshot with one visible task family and harness version."""
    return LeaderboardGroupsRead(
        version="before",
        archived=False,
        groups=list(groups),
        tasks=[
            LeaderboardGroupTaskChoice(
                task_id=TASK, task_name="task", org="org", versions=[1]
            )
        ],
        run_groups=[],
        task_versions=[1],
        harness_versions={"codex": ["1.0"]},
    )


@pytest.fixture
def reader(monkeypatch):
    """Serve fake group data while checking the reader and query inputs."""
    benchmark = SimpleNamespace(
        benchmark_id=BENCHMARK,
        visibility="private",
        archived_at=None,
        deletion_started_at=None,
    )
    principal = object()
    hidden_group, hidden_task = UUID(int=20), UUID(int=21)
    alias, second_version = UUID(int=22), UUID(int=23)
    visible_tasks = [
        SimpleNamespace(task_id=alias, org="org", name="task", version=1),
        SimpleNamespace(task_id=second_version, org="org", name="task", version=2),
    ]
    saved_tasks = {
        TASK: (SimpleNamespace(task_id=TASK, org="org", name="task"), False),
        hidden_task: (
            SimpleNamespace(task_id=hidden_task, org="secret", name="task"),
            False,
        ),
    }
    visible_definition = definition(GROUP, "Visible")
    hidden_definition = definition(hidden_group, "Hidden")
    hidden_definition["task_ids"] = [str(hidden_task)]
    hidden_definition["task_families"] = {str(hidden_task): ["secret", "task"]}
    stored = [visible_definition, hidden_definition]
    evidence = sa.select(sa.literal("pool").label("round_pool")).cte("evidence")
    run_id = UUID(int=24)
    run = SimpleNamespace(group_id=run_id, created_at=datetime(2026, 1, 1, tzinfo=UTC))
    state = SimpleNamespace(
        executed=[],
        benchmark=benchmark,
        principal=principal,
        alias=alias,
        stored=stored,
        run_id=run_id,
        evidence_builds=0,
    )

    class Session:
        """Answer the eligible-count query for the visible run pool."""

        async def execute(self, statement):
            """Check that the query groups the same evidence by run pool."""
            sql = str(statement.compile(dialect=postgresql.dialect()))
            assert not statement._where_criteria
            assert "FROM evidence" in sql
            assert "GROUP BY evidence.round_pool" in sql
            state.executed.append(sql)
            return SimpleNamespace(all=lambda: [(str(run_id), 3)])

    state.session = Session()

    async def definitions(owner, session):
        """Return definitions only for the benchmark that owns them."""
        assert owner.benchmark_id == BENCHMARK
        assert session is state.session
        return stored

    async def inputs_for(session, actual_benchmark, actual_principal):
        """Expose only this principal's run."""
        assert session is state.session
        assert actual_benchmark is benchmark
        assert actual_principal is principal
        return [], [(run,)]

    def evidence_for(actual_benchmark, actual_principal):
        """Expose only this principal's evidence, counting each build of it."""
        assert actual_benchmark is benchmark
        assert actual_principal is principal
        state.evidence_builds += 1
        return evidence

    async def visible_for(session, actual_benchmark, actual_principal):
        """Return this principal's visible task versions."""
        assert session is state.session
        assert actual_benchmark is benchmark
        assert actual_principal is principal
        return visible_tasks

    async def members_for(session, actual_benchmark):
        """Both families remain members even though only one is visible."""
        assert session is state.session
        assert actual_benchmark is benchmark
        return frozenset({("org", "task"), ("secret", "task")})

    async def fetch(session, statement):
        """Honor the selected IDs in the saved-task query."""
        assert session is state.session
        assert len(statement._where_criteria) == 1
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "tasks.task_id = ANY" in sql
        values = statement.compile(dialect=postgresql.dialect()).params.values()
        requested = next(v for v in values if isinstance(v, list))
        return [saved_tasks[task_id] for task_id in requested if task_id in saved_tasks]

    async def harnesses(session, actual_evidence):
        """Return choices only from this principal's evidence."""
        assert session is state.session
        assert actual_evidence is evidence
        return {"codex": ["1.0"]}, {"codex": {"1.0": [("provider", "model")]}}

    def visible_to(actual_principal):
        """Accept only the viewer for whom these rows were selected."""
        assert actual_principal is principal
        return sa.true()

    monkeypatch.setattr(GroupOwner, "definitions", definitions)
    monkeypatch.setattr(subject, "_group_inputs", inputs_for)
    monkeypatch.setattr(subject, "benchmark_evidence", evidence_for)
    monkeypatch.setattr(subject, "visible_benchmark_group_tasks", visible_for)
    monkeypatch.setattr(subject, "benchmark_member_families", members_for)
    monkeypatch.setattr(subject, "fetch_rows", fetch)
    monkeypatch.setattr(subject, "observed_harness_choices", harnesses)
    monkeypatch.setattr(subject, "visible_to", visible_to)
    return state


class NoWrites:
    """Reject access that a stale save must never reach."""

    async def scalars(self, statement):
        """Fail when a stale save tries to load writable rows."""
        raise AssertionError("stale save reached the writable group query")


async def test_stale_group_save_refuses_before_any_write(monkeypatch) -> None:
    """A stale settings token cannot replace a newer saved group."""
    benchmark = SimpleNamespace(benchmark_id=UUID(int=2))
    principal = object()
    session = NoWrites()
    group = LeaderboardComparisonGroup(group_id=GROUP, name="Saved", legacy=True)
    current = LeaderboardGroupsRead(
        version="new-token",
        archived=False,
        groups=[group],
        tasks=[],
        run_groups=[],
        task_versions=[],
        harness_versions={},
    )

    async def read(actual_session, actual_benchmark, actual_principal):
        """Return this owner's settings only for the requested reader."""
        assert actual_session is session
        assert actual_benchmark is benchmark
        assert actual_principal is principal
        return current

    monkeypatch.setattr(subject, "read_groups", read)
    request = LeaderboardGroupsWrite(version="old-token", groups=[group])

    with pytest.raises(CustomBenchmarkConflict, match="settings changed"):
        await subject.write_groups(session, benchmark, principal, request)


async def test_save_updates_order_deletes_removed_and_keeps_hidden(writer) -> None:
    """A save changes only this benchmark and preserves inaccessible settings."""
    kept, hidden, added = UUID(int=10), UUID(int=11), UUID(int=12)
    removed, foreign = UUID(int=13), UUID(int=14)
    hidden_group = group(hidden, "Hidden", unavailable=True)
    hidden_row = row(hidden, "Private definition", 2)
    foreign_row = row(foreign, "Other owner", 0, OTHER_BENCHMARK)
    writer.session = GroupSession(
        [row(removed, "Removed", 0), row(kept, "Before", 1), hidden_row, foreign_row]
    )
    writer.current = current(
        group(removed, "Removed"), group(kept, "Before"), hidden_group
    )
    writer.hidden = {hidden: hidden_group}
    request = LeaderboardGroupsWrite(
        version="before",
        groups=[group(kept, "After"), hidden_group, group(added, "Added")],
    )

    result = await subject.write_groups(
        writer.session, writer.benchmark, writer.principal, request
    )

    own = sorted(
        (r for r in writer.session.rows if r.custom_benchmark_id == BENCHMARK),
        key=lambda r: r.position,
    )
    assert [r.group_id for r in own] == [kept, hidden, added]
    assert [r.position for r in own] == [0, 1, 2]
    assert own[0].definition["name"] == "After"
    assert own[0].definition["task_families"] == {str(TASK): ["org", "task"]}
    assert hidden_row.definition["name"] == "Private definition"
    assert own[2].definition["name"] == "Added"
    assert foreign_row in writer.session.rows
    assert [g.name for g in result.groups] == ["After", "Hidden", "Added"]
    assert result.version == "after"
    assert writer.notices == [BENCHMARK]


async def test_unchanged_save_preserves_definition_without_notice(writer) -> None:
    """Saving an unchanged group flushes without waking comparison readers."""
    saved = row(GROUP, "Saved", 0)
    writer.session = GroupSession([saved])
    writer.current = current(group(GROUP, "Saved"))
    request = LeaderboardGroupsWrite(version="before", groups=[group(GROUP, "Saved")])

    result = await subject.write_groups(
        writer.session, writer.benchmark, writer.principal, request
    )

    assert writer.session.flushed
    assert writer.session.rows == [saved]
    assert saved.definition == definition(GROUP, "Saved")
    assert [g.name for g in result.groups] == ["Saved"]
    assert writer.notices == []


async def test_group_summary_masks_hidden_families_and_replaces_unreadable_alias(
    reader,
):
    """A readable family keeps its group while hidden evidence is redacted."""
    result = await subject.read_groups(
        reader.session, reader.benchmark, reader.principal, summary_only=True
    )

    visible, hidden = result.groups
    assert visible.name == "Visible"
    assert visible.task_ids == [reader.alias]
    assert not visible.unavailable
    assert hidden.name == "Hidden"
    assert hidden.unavailable
    assert hidden.task_ids == []
    assert hidden.run_group_ids == []
    assert hidden.harness_versions == {}
    assert reader.executed == []
    # Building the evidence query was most of this read's cost (STA-970).
    assert reader.evidence_builds == 0


async def test_group_summary_masks_a_group_of_unreadable_runs(reader):
    """A group limited to runs this viewer cannot read is unavailable; one limited to
    a run they can read is not."""
    for group_id, run_id in (
        (UUID(int=25), reader.run_id),
        (UUID(int=26), UUID(int=27)),
    ):
        limited = definition(group_id, f"Runs {group_id.int}")
        limited["run_group_ids"] = [str(run_id)]
        reader.stored.append(limited)

    result = await subject.read_groups(
        reader.session, reader.benchmark, reader.principal, summary_only=True
    )

    readable, unreadable = result.groups[2:]
    assert not readable.unavailable
    assert readable.run_group_ids == [reader.run_id]
    assert unreadable.unavailable
    assert unreadable.run_group_ids == []


async def test_group_editor_offers_visible_versions_and_observed_runs(reader):
    """The full editor groups visible versions and counts authorized runs."""
    result = await subject.read_groups(
        reader.session,
        reader.benchmark,
        reader.principal,
        legacy=SimpleNamespace(version="legacy-v1"),
    )

    assert [(t.task_id, t.org, t.task_name, t.versions) for t in result.tasks] == [
        (reader.alias, "org", "task", [1, 2])
    ]
    assert result.task_versions == [1, 2]
    assert [(r.group_id, r.eligible_trials) for r in result.run_groups] == [
        (UUID(int=24), 3)
    ]
    assert result.harness_versions == {"codex": ["1.0"]}
    assert result.harness_models == {"codex": {"1.0": [("provider", "model")]}}
    assert result.version
    assert len(reader.executed) == 1
    assert reader.evidence_builds == 1


def test_group_validation_rejects_duplicate_blank_and_changed_legacy():
    """A save keeps names and identities unique and cannot edit legacy filters."""
    first = group(GROUP, "First")
    other = group(UUID(int=30), " first ")
    with pytest.raises(CustomBenchmarkInvalid, match="unique group names"):
        subject.validate_groups(current(first), [first, other])
    with pytest.raises(CustomBenchmarkInvalid, match="unique group names"):
        subject.validate_groups(current(first), [first, group(GROUP, "Different")])
    with pytest.raises(CustomBenchmarkInvalid, match="name must not be blank"):
        subject.validate_groups(current(), [group(UUID(int=31), "  ")])
    legacy = LeaderboardComparisonGroup(
        group_id=UUID(int=32), name="Legacy", legacy=True
    )
    subject.validate_groups(current(legacy), [legacy.model_copy(deep=True)])
    changed = legacy.model_copy(update={"task_version_to": 2})
    with pytest.raises(CustomBenchmarkInvalid, match="preserve their original"):
        subject.validate_groups(current(legacy), [changed])


async def test_version_vectors_use_owned_snapshots_and_slot_overrides(monkeypatch):
    """A current slot overrides its snapshot while other versions remain distinct."""
    other_task, secret_task = UUID(int=40), UUID(int=41)
    run_id = UUID(int=42)
    task_one = SimpleNamespace(task_id=TASK, org="org", name="task", version=1)
    task_two = SimpleNamespace(task_id=other_task, org="org", name="task", version=2)
    secret = SimpleNamespace(task_id=secret_task, org="secret", name="task", version=1)
    members = [
        {"task_id": str(TASK), "task_digest": "old"},
        {"task_id": str(other_task), "task_digest": "version-two"},
        {"task_id": str(secret_task), "task_digest": "secret"},
    ]
    snapshots = [
        SimpleNamespace(benchmark_id=BENCHMARK, digest="snapshot", members=members),
        SimpleNamespace(benchmark_id=OTHER_BENCHMARK, digest="snapshot", members=[]),
    ]
    tasks = {task.task_id: task for task in (task_one, task_two, secret)}
    session = object()

    async def fetch(actual_session, statement):
        """Filter snapshots by owner/digest and task rows by requested IDs."""
        assert actual_session is session
        compiled = statement.compile(dialect=postgresql.dialect())
        entity = statement.column_descriptions[0]["entity"]
        if entity is subject.BenchmarkMembershipSnapshot:
            assert len(statement._where_criteria) == 2
            owner_filter, digest_filter = statement._where_criteria
            assert owner_filter.left.key == "benchmark_id"
            assert owner_filter.operator is sa.sql.operators.eq
            assert digest_filter.left.key == "digest"
            assert digest_filter.operator is sa.sql.operators.in_op
            owner = compiled.params["benchmark_id_1"]
            digests = compiled.params["digest_1"]
            return [
                (s,)
                for s in snapshots
                if s.benchmark_id == owner and s.digest in digests
            ]
        assert entity is subject.Task
        assert len(statement._where_criteria) == 1
        assert "tasks.task_id = ANY" in str(compiled)
        ids = next(v for v in compiled.params.values() if isinstance(v, list))
        return [(tasks[task_id],) for task_id in ids if task_id in tasks]

    monkeypatch.setattr(subject, "fetch_rows", fetch)
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK)
    runs = [(SimpleNamespace(group_id=run_id, benchmark_snapshot_digest="snapshot"),)]
    slots = [(run_id, task_one, "slot-override")]

    result = await subject._version_vectors(
        session, benchmark, slots, runs, {("org", "task"): "family"}
    )

    assert result == {
        str(run_id): {"family": [(1, "slot-override"), (2, "version-two")]}
    }


def test_exclusion_compiles_expected_boundaries_and_model_identity():
    """The SQL expression retains each boundary and provider/model pair."""
    from sqlalchemy.dialects.postgresql import JSONB

    evidence = sa.table(
        "evidence",
        sa.column("round_pool", sa.String),
        sa.column("executed_version", sa.Integer),
        sa.column("config", JSONB),
    )
    families = sa.table("families", sa.column("alias", sa.String))
    selected = LeaderboardComparisonGroup(
        group_id=GROUP,
        name="Selected",
        task_version_from=2,
        task_version_to=4,
        harness_versions={"codex": ["1.0"]},
        harness_models={"codex": {"1.0": [("provider", "model")]}},
    )
    expression = subject._exclusion(evidence, families, selected, {"run-1"})
    compiled = sa.select(expression).compile(dialect=postgresql.dialect())
    unrestricted = sa.select(
        subject._exclusion(evidence, families, selected, None)
    ).compile(dialect=postgresql.dialect())

    assert [outcome.value for _, outcome in expression.whens] == [
        "Run group not selected",
        "Task family not selected",
        "Task version outside range",
        "Harness not allowed",
        "Harness version not allowed",
        "Model not allowed",
    ]
    assert compiled.params["param_1"] is True
    assert compiled.params["round_pool_1"] == ["run-1"]
    assert unrestricted.params["param_1"] is False
    assert compiled.params["executed_version_1"] == 2
    assert compiled.params["executed_version_2"] == 4
    assert compiled.params["param_5"] == {"codex": ["1.0"]}
    assert compiled.params["param_8"] == {
        "codex": {"1.0": [{"provider": "provider", "model": "model"}]}
    }
    assert compiled.params["config_3"] == "model_provider"
    assert compiled.params["config_4"] == "model_name"
    assert "families.alias IS NULL" in str(compiled)
