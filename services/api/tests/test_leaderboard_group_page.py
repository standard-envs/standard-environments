"""Leaderboard group pages and partitions. Saved-group writes are another ticket."""

import hashlib
import json
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import (
    BenchmarkLeaderboardRow,
    LeaderboardComparisonGroup,
    LeaderboardGroupTaskChoice,
)
from ge_api.services import leaderboard_groups as subject
from ge_api.services.leaderboard_facets import FacetFilter
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    ScoredConfiguration,
)
from ge_core.ports.identity import Principal, Role

TASK = UUID("00000000-0000-0000-0000-000000000001")
OTHER = UUID("00000000-0000-0000-0000-000000000002")
GROUP = UUID("00000000-0000-0000-0000-000000000021")
BENCH = UUID("00000000-0000-0000-0000-000000000022")
RUN = UUID("00000000-0000-0000-0000-000000000031")
EXTRA = UUID("00000000-0000-0000-0000-000000000032")
TRIAL = UUID("00000000-0000-0000-0000-000000000041")
JOB = UUID("00000000-0000-0000-0000-000000000042")
ROOT = UUID("00000000-0000-0000-0000-000000000043")
CONFIG_KEY = json.dumps(["openai", "gpt", "medium"])
PRINCIPAL = Principal(user_id="owner", role=Role.CONTRIBUTOR)
EARLY = "earlier-partition"
LATER = "later-partition"


def _digest(value: object) -> str:
    """sha256 of sorted compact JSON, not the production digest helper."""
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


_REVISION_VECTOR = {str(TASK): [[3, "rev"]]}
SEPARATE = _digest({"group_id": str(GROUP), "task_versions": _REVISION_VECTOR})
COMBINED = _digest({"group_id": str(GROUP)})
PROJECTED = _digest(
    {"model_provider": "openai", "model_name": "gpt", "reasoning_effort": "medium"}
)
REVISION = _digest(_REVISION_VECTOR)[7:15]


def _sql(statement: Any) -> str:
    """The statement as Postgres SQL, so a changed clause is visible."""
    return str(statement.compile(dialect=postgresql.dialect()))


def _params(statement: Any) -> dict[str, Any]:
    """Bound values of one statement, keyed as the compiler names them."""
    return dict(statement.compile(dialect=postgresql.dialect()).params)


def _uuids(statement: Any) -> set[UUID]:
    """Every UUID this statement binds, including each id inside an array."""
    found: set[UUID] = set()
    for value in _params(statement).values():
        if isinstance(value, UUID):
            found.add(value)
        elif isinstance(value, (list, tuple, set)):
            found.update(item for item in value if isinstance(item, UUID))
    return found


class _Result:
    """Rows a fake execute returns, both by iteration and by all()."""

    def __init__(self, rows: list[object]) -> None:
        """Remember the rows this statement's shape selected."""
        self._rows = rows

    def mappings(self) -> "_Result":
        """Member rows already use the selected column names."""
        return self

    def all(self) -> list[object]:
        """Every row, as SQLAlchemy's result does."""
        return list(self._rows)

    def __iter__(self) -> object:
        """Iterate the same rows a direct `for` over the result sees."""
        return iter(self._rows)


def _keys(statement: Any) -> list[str | None]:
    """Column keys of the outer select, ignoring nested reads."""
    columns = getattr(statement, "selected_columns", None)
    if columns is None:
        return []
    return [getattr(column, "key", None) for column in columns]


def _kind(statement: Any) -> str:
    """Which read this statement is, from the columns it selects."""
    keys = _keys(statement)
    if "seat_name" in keys:
        return "seats"
    if "step_results" in keys:
        return "steps"
    if "config_key" in keys:
        return "configs"
    if "partition_id" in keys:
        return "partitions"
    if keys[:1] == ["exclusion"]:
        return "excluded"
    if "definition" in keys:
        return "definitions"
    if keys == ["round_pool"]:
        return "pools"
    if keys[:3] == ["org", "name", "ordinal"]:
        return "members"
    if keys[:2] == ["group_id", "task_id"]:
        return "slots"
    if keys[:2] == ["group_id", "dataset_id"]:
        return "runs"
    if keys[:3] == ["task_id", "org", "name"] and keys[-1] is None:
        return "chosen"
    if keys[:3] == ["task_id", "org", "name"]:
        return "visible"
    raise AssertionError(f"unclassified statement columns: {keys}")


def _task() -> SimpleNamespace:
    """One visible member family."""
    return SimpleNamespace(task_id=TASK, org="acme", name="one", version=3)


def _bench(benchmark_id: UUID = BENCH) -> CustomBenchmark:
    """A benchmark object with the two fields the group reads use."""
    # Review finding (these type ignores are unused) shown invalid: mypy follows
    # the imports, so the stand-in is not a CustomBenchmark or an AsyncSession.
    # Casting it is what `uv run mypy` on this file accepts. Typing the statement
    # as Any is the part of that finding that was right.
    return cast(
        CustomBenchmark,
        SimpleNamespace(
            benchmark_id=benchmark_id,
            owner_id="owner",
            visibility="private",
            archived_at=None,
            deletion_started_at=None,
        ),
    )


def _group(mode: str = "combine", **changes: object) -> LeaderboardComparisonGroup:
    """One saved comparison over the member task."""
    values: dict[str, object] = {
        "group_id": GROUP,
        "name": "Frontier",
        "task_ids": [TASK],
        "task_versions": mode,
        "task_version_from": 1,
        "task_version_to": 3,
    }
    return LeaderboardComparisonGroup.model_validate(values | changes)


def _run(group_id: UUID) -> tuple[SimpleNamespace]:
    """One run row shaped as a selected RunGroup."""
    return (SimpleNamespace(group_id=group_id),)


def _document(harness: str, **changes: object) -> dict[str, object]:
    """One stored configuration, with the fields a merge compares."""
    values: dict[str, object] = {
        "model_provider": "openai",
        "model_name": "gpt",
        "harness": harness,
        "harness_version": "1",
        "reasoning_effort": "medium",
        "model_quantization": None,
        "model_parameters": {"temperature": 0},
        "model_load_settings": {"kv_cache": "f16"},
        "agent_options": {"temperature": 0, "top_p": 1},
    }
    return values | changes


def _sample() -> dict[str, object]:
    """One scored attempt the row builder can present."""
    return {
        "included": True,
        "config": _document("harbor"),
        "executed_task_id": TASK,
        "task_digest": "task-digest",
        "config_digest": "config-digest",
        "original_config_digest": "d1",
        "executed_version": 3,
        "task_name": "one",
        "task_key": str(TASK),
        "trial_id": TRIAL,
        "root_trial_id": ROOT,
        "job_id": JOB,
        "round_pool": str(RUN),
        "sample_round": 1,
        "reward": 1,
    }


def _scored() -> ScoredConfiguration:
    """One complete round of the projected configuration."""
    return ScoredConfiguration(
        rounds=1,
        covered_tasks=1,
        next_round_covered_tasks=0,
        mean_score=1.0,
        attempts={str(TASK): 1},
        successes={str(TASK): 1},
        judges=[],
        samples=[_sample()],
        observed={"d1": ("high",), "d2": ()},
    )


def _answers(partition: str) -> dict[str, list[object]]:
    """Rows each kind of read returns when its filter matches."""
    task = _task()
    return {
        "runs": [_run(RUN), _run(EXTRA)],
        "slots": [(RUN, task, "digest")],
        "members": [("acme", "one", 0)],
        "visible": [(task, True)],
        "chosen": [(task, True)],
        "definitions": [],
        "excluded": [("Harness not allowed", 2)],
        "partitions": [(partition, [str(RUN), str(EXTRA)], 1, 4)],
        "configs": [
            (CONFIG_KEY, "d1", _document("harbor")),
            (
                CONFIG_KEY,
                "d2",
                _document(
                    "terminus",
                    model_quantization="awq",
                    model_parameters={"temperature": 1},
                    model_load_settings={"kv_cache": "q8"},
                    agent_options={"temperature": 0, "top_p": 2},
                ),
            ),
        ],
        "pools": [str(RUN)],
    }


def _session(answers: dict[str, list[object]] | None = None) -> AsyncSession:
    """A session whose reads answer from the statement's clause and bound ids."""
    rows = answers if answers is not None else _answers(SEPARATE)
    catalog = {
        "runs": BENCH,
        "slots": BENCH,
        "members": BENCH,
        "visible": BENCH,
        "chosen": TASK,
        "seats": ROOT,
        "steps": TRIAL,
        "definitions": BENCH,
    }

    async def execute(statement: object) -> _Result:
        """Rows for this statement's kind, and none for another benchmark or task."""
        kind = _kind(statement)
        expected = catalog.get(kind)
        if expected is not None and expected not in _uuids(statement):
            return _Result([])
        return _Result(list(rows.get(kind, [])))

    async def scalars(statement: object) -> list[object]:
        """The same filter for a scalar read."""
        kind = _kind(statement)
        expected = catalog.get(kind)
        if expected is not None and expected not in _uuids(statement):
            return []
        return list(rows.get(kind, []))

    return cast(AsyncSession, SimpleNamespace(execute=execute, scalars=scalars))


def _patch(monkeypatch: object) -> list[tuple[int, int, bool]]:
    """Stand in for scoring, ordering and score flags, recording the page request."""
    asked: list[tuple[int, int, bool]] = []

    async def state(_session: object, task_ids: list[UUID]) -> tuple[bool, bool]:
        """Updating when the page asks about some other task."""
        if list(task_ids) != [TASK]:
            return True, True
        return False, False

    async def score(
        _session: object, _samples: object, task_keys: list[str]
    ) -> dict[str, ScoredConfiguration]:
        """The projected round when the page scores this task, else nothing."""
        if list(task_keys) != [str(TASK)]:
            return {}
        return {CONFIG_KEY: _scored()}

    async def order(
        _session: object,
        ranked: list[BenchmarkLeaderboardRow],
        _roots: object,
        _sort: object,
        *,
        offset: int,
        limit: int,
        include_usage: bool,
        **_rest: object,
    ) -> list[BenchmarkLeaderboardRow]:
        """The requested slice, so a wrong offset or limit is the slice returned."""
        asked.append((offset, limit, include_usage))
        return list(ranked)[offset : offset + limit]

    monkeypatch.setattr(subject, "scores_state", state)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "score_samples", score)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "order_page", order)  # type: ignore[attr-defined]
    return asked


def _evidence() -> sa.CTE:
    """A stand-in evidence CTE with the columns a group page filters."""
    return sa.select(
        sa.literal("acme").label("task_org"),
        sa.literal("one").label("family_name"),
        sa.literal(3).label("executed_version"),
        sa.literal(str(RUN)).label("round_pool"),
        sa.literal({"harness": "harbor"}, type_=postgresql.JSONB).label("config"),
        sa.literal("digest").label("config_digest"),
        sa.literal(TASK).label("task_id"),
    ).cte("group_evidence")


def _source(
    partitions: dict[str, tuple[str, str]],
    *,
    members: frozenset[tuple[str, str]] | None = frozenset({("acme", "one")}),
    runs: list[tuple[SimpleNamespace]] | None = None,
) -> subject.GroupEvidence:
    """Evidence whose partition callback returns the map this test named."""

    async def listed(
        _families: dict[tuple[str, str], str],
    ) -> dict[str, tuple[str, str]]:
        """The partitions this test built."""
        return partitions

    return subject.GroupEvidence(
        owner_id=BENCH,
        evidence=_evidence(),
        runs=runs if runs is not None else [_run(RUN), _run(EXTRA)],
        visible_tasks=cast(list[Task], [_task()]),
        stored=[],
        partitions=listed,
        members=members,
    )


def test_separate_task_versions_get_their_own_partition() -> None:
    """A separate group labels each revision set; a combined group pools them."""
    vector = {str(RUN): {str(TASK): [(3, "rev")]}}
    separate = subject._partitions(_group("separate"), vector, [_run(RUN)])
    combined = subject._partitions(_group("combine"), vector, [_run(RUN)])

    assert separate[str(RUN)] == (
        SEPARATE,
        f"Task v3 · revision set {REVISION}",
    )
    assert combined[str(RUN)] == (COMBINED, "All allowed values combined")


def test_classify_executions_binds_the_selected_family() -> None:
    """With no prepared family rows, the select binds the family's alias."""
    # Review finding (walk every `_exclusion` branch here) shown invalid: `_exclusion`
    # is STA-603's function, and this file stays out of it. The bound family alias is
    # the part this ticket owns. The boundary reasons belong in that ticket's tests.
    families = {("acme", "one"): str(TASK)}
    statement = subject.classify_executions(_evidence(), families, _group(), None)
    sql = _sql(statement)

    values = set(map(str, _params(statement).values()))
    assert "selected_families" in sql
    assert "Task family not selected" in values
    assert str(TASK) in values


def test_projected_configuration_id_follows_provider_model_and_effort() -> None:
    """The projected id is the digest of provider, model and effort, in that order."""
    assert subject.projected_configuration_id(CONFIG_KEY) == PROJECTED


def test_merge_marks_a_field_that_differs_across_originals() -> None:
    """Two originals that disagree mark the row mixed and drop the disagreed object."""
    row = BenchmarkLeaderboardRow(
        configuration_id=PROJECTED,
        configuration=public_configuration(_document("harbor"), [], levels=("high",)),
        mean_score=1.0,
        completed_rounds=1,
        task_count=1,
        covered_tasks=1,
        next_round_covered_tasks=0,
        pass_at_k={"1": 1.0},
        evidence=[],
    )
    subject.merge_original_configurations(
        row,
        [
            ("d1", _document("harbor")),
            (
                "d2",
                _document(
                    "terminus",
                    model_quantization="awq",
                    model_parameters={"temperature": 1},
                    model_load_settings={"kv_cache": "q8"},
                    agent_options={"temperature": 0, "top_p": 2},
                ),
            ),
        ],
        {"d1": ("high",), "d2": ()},
    )

    assert row.configuration.harness == "Mixed (harbor, terminus)"
    assert row.configuration.harness_version == "1"
    assert row.configuration.model_quantization == "Mixed (Unspecified, awq)"
    assert row.configuration.model_parameters is None
    assert row.configuration.model_load_settings is None
    assert row.configuration.agent_options == {"temperature": 0, "top_p": "Mixed"}
    assert [item["configuration_id"] for item in row.original_configurations] == [
        "d1",
        "d2",
    ]


def test_shared_fields_of_a_missing_group_are_none() -> None:
    """A comparison that is not there has no shared fields."""
    assert subject._shared(None) is None


def test_stored_definition_keeps_only_the_groups_families() -> None:
    """A task the group did not choose is not part of the stored families."""
    tasks = [
        LeaderboardGroupTaskChoice(
            task_id=TASK, task_name="one", org="acme", versions=[3]
        ),
        LeaderboardGroupTaskChoice(
            task_id=OTHER, task_name="two", org="acme", versions=[1]
        ),
    ]

    stored = subject.stored_definition(_group(), tasks)

    assert stored["task_families"] == {str(TASK): ["acme", "one"]}
    assert stored["group_id"] == str(GROUP)
    assert stored["name"] == "Frontier"


def test_saved_definitions_are_looked_up_by_group_id() -> None:
    """Each stored document is found by its group id."""
    first = {"group_id": str(GROUP), "name": "Frontier"}
    second = {"group_id": str(OTHER), "name": "Other"}

    assert subject.saved_definitions([first, second]) == {
        str(GROUP): first,
        str(OTHER): second,
    }


def test_group_rows_keep_only_the_groups_tasks() -> None:
    """A task the group does not list is not handed to that group."""
    assert subject.group_rows(_group(), {TASK: "one", OTHER: "two"}) == ["one"]


def test_harness_choices_list_versions_and_named_models() -> None:
    """A harness with no model is still offered; a named model is paired with it."""
    versions, models = subject.harness_choices(
        cast(
            Sequence[Row[Any]],
            [
                ("harbor", "1", None, None, "medium", "d"),
                ("harbor", "2", "openai", "gpt", "medium", "d"),
            ],
        )
    )

    assert versions == {"harbor": ["1", "2"]}
    assert models == {"harbor": {"2": [("openai", "gpt")]}}


async def test_observed_choices_come_from_the_evidence_config() -> None:
    """The choice read selects this evidence CTE's config keys, then groups them."""
    evidence = sa.select(
        sa.literal({"harness": "harbor"}, type_=postgresql.JSONB).label("config"),
        sa.literal("digest").label("config_digest"),
    ).cte("observed_evidence")
    seen: list[Any] = []

    async def execute(statement: Any) -> _Result:
        """The one observed row; the assertions check which columns were selected."""
        seen.append(statement)
        return _Result([("harbor", "1", "openai", "gpt", "medium", "d")])

    versions, models = await subject.observed_harness_choices(
        cast(AsyncSession, SimpleNamespace(execute=execute)), evidence
    )

    json_keys = [
        value
        for name, value in _params(seen[0]).items()
        if name.startswith("config_") and isinstance(value, str)
    ]
    assert json_keys == [
        "harness",
        "harness_version",
        "model_provider",
        "model_name",
        "reasoning_effort",
    ]
    assert _keys(seen[0]) == [*json_keys, "config_digest"]
    assert "FROM observed_evidence" in _sql(seen[0])
    assert versions == {"harbor": ["1"]}
    assert models == {"harbor": {"1": [("openai", "gpt")]}}


def test_visible_run_scope_names_this_benchmark() -> None:
    """The run scope is this benchmark's, not another one's."""
    scope = sa.and_(*subject.visible_run_scope(_bench(), PRINCIPAL))
    assert BENCH in _uuids(scope)
    assert "owner" in set(map(str, _params(scope).values()))


def test_member_families_are_this_benchmarks() -> None:
    """The family read is filtered to this benchmark."""
    statement = subject._member_families(_bench())
    assert BENCH in _uuids(statement)
    assert "ordinal" in _sql(statement)


async def test_member_families_return_only_the_bound_benchmark() -> None:
    """A read of another benchmark yields no families."""
    session = _session()

    found = await subject.benchmark_member_families(session, _bench())
    empty = await subject.benchmark_member_families(
        session,
        _bench(OTHER),
    )

    assert found == frozenset({("acme", "one")})
    assert empty == frozenset()


def test_benchmark_evidence_is_this_benchmarks_private_pool() -> None:
    """The evidence CTE is built for this benchmark."""
    evidence = subject.benchmark_evidence(_bench(), PRINCIPAL)
    assert evidence.name == "group_evidence"
    assert BENCH in _uuids(evidence.element)


async def test_group_evidence_reads_only_this_benchmarks_runs() -> None:
    """Runs and slots come back only for the benchmark the statements name."""
    session = _session()

    _evidence_cte, slots, runs = await subject.benchmark_group_evidence(
        session,
        _bench(),
        PRINCIPAL,
    )
    _evidence_cte, other_slots, other_runs = await subject.benchmark_group_evidence(
        session,
        _bench(OTHER),
        PRINCIPAL,
    )

    assert [row[0].group_id for row in runs] == [RUN, EXTRA]
    assert slots[0][0] == RUN
    assert other_runs == []
    assert other_slots == []


async def test_visible_tasks_are_this_benchmarks_members() -> None:
    """The task read returns this benchmark's family and no other benchmark's."""
    session = _session()

    found = await subject.visible_benchmark_group_tasks(
        session,
        _bench(),
        PRINCIPAL,
    )
    empty = await subject.visible_benchmark_group_tasks(
        session,
        _bench(OTHER),
        PRINCIPAL,
    )

    assert [(task.org, task.name) for task in found] == [("acme", "one")]
    assert empty == []


async def test_group_page_scores_the_chosen_partition(monkeypatch: object) -> None:
    """The later partition is scored; picking the first label would score the other."""
    asked = _patch(monkeypatch)
    scored: list[Any] = []
    inner = subject.score_samples

    async def watch(
        session: AsyncSession, samples: Any, task_keys: list[str]
    ) -> dict[str, ScoredConfiguration]:
        """Remember the samples statement the page built for the chosen partition."""
        scored.append(samples)
        return await inner(session, samples, task_keys)

    monkeypatch.setattr(subject, "score_samples", watch)  # type: ignore[attr-defined]
    answers = _answers(EARLY)
    steps = [{"step_name": "review", "verifier_result": {"rewards": {"reward": 0.5}}}]
    answers["steps"] = [(TRIAL, steps, {"review/reward": 0.5})]
    answers["partitions"] = [
        (LATER, [str(EXTRA)], 3, 7),
        (EARLY, [str(RUN)], 1, 4),
    ]
    page = await subject.group_page(
        _session(answers),
        PRINCIPAL,
        _group("separate"),
        _source(
            {
                str(RUN): (EARLY, "Earlier revision"),
                str(EXTRA): (LATER, "Later revision"),
            }
        ),
        LATER,
        5,
        0,
    )

    by_id = {option.partition_id: option for option in page.partitions}
    bound = {str(value) for value in _params(scored[0]).values()}
    assert [option.partition_id for option in page.partitions] == [EARLY, LATER]
    assert page.partition_id == LATER
    assert LATER in bound
    assert EARLY not in bound
    assert by_id[LATER].label == "Later revision"
    assert page.exclusions["Runs without eligible graded attempts"] == 1
    assert page.items[0].step_scores == {"review": 0.5}
    assert page.workflows and page.workflows.steps == ["review"]
    assert page.items[0].configuration_id == PROJECTED
    assert page.items[0].configuration.harness == "Mixed (harbor, terminus)"
    assert page.items[0].configuration.agent_options["top_p"] == "Mixed"
    assert page.total == 1
    assert page.limit == 5
    assert page.offset == 0
    assert page.scores_updating is False
    assert page.scores_stale is False
    assert page.ignore_task_versions is False
    assert asked == [(0, 5, True)]


async def test_live_group_filters_ranked_and_unfinished_before_paging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing the leader shifts the slice, keeps ranks and filters progress too."""
    source = _source(
        {str(RUN): (COMBINED, "All")},
        members=frozenset({("acme", "one"), ("acme", "two")}),
    )
    source.visible_tasks.append(Task(task_id=OTHER, org="acme", name="two", version=3))
    answers = _answers(COMBINED)
    answers["chosen"].append((source.visible_tasks[1], True))
    answers["partitions"] = [(COMBINED, [str(RUN)], 2, 8)]
    answers["configs"] = []
    scored = {}
    for i, score in enumerate((1.0, 0.75, 0.5, 0.9, 0.25)):
        name = f"model-{i}"
        key = json.dumps(["openai", name, "medium"])
        config = _document("harbor", model_name=name)
        covered = source.visible_tasks[: 2 if i < 3 else 1]
        samples = [
            dict(
                _sample(),
                config=config,
                trial_id=uuid4(),
                root_trial_id=uuid4(),
                task_key=str(task.task_id),
                executed_task_id=task.task_id,
                task_name=task.name,
                reward=score,
                original_config_digest=name,
            )
            for task in covered
        ]
        answers["configs"].append((key, name, config))
        scored[key] = ScoredConfiguration(
            rounds=int(i < 3),
            covered_tasks=len(covered),
            next_round_covered_tasks=int(i >= 3),
            mean_score=score,
            attempts={str(task.task_id): 1 for task in covered},
            successes={str(task.task_id): int(score == 1) for task in covered},
            judges=[],
            samples=samples,
        )
    monkeypatch.setattr(subject, "scores_state", AsyncMock(return_value=(False, False)))
    monkeypatch.setattr(subject, "score_samples", AsyncMock(return_value=scored))
    page = await subject.group_page(
        _session(answers),
        PRINCIPAL,
        _group(task_ids=[TASK, OTHER]),
        source,
        COMBINED,
        1,
        1,
        include_usage=False,
        filters=FacetFilter(max_score=0.75),
    )
    assert [(row.rank, row.mean_score) for row in page.items] == [(3, 0.5)]
    assert page.total == 2
    assert [row.mean_score for row in page.incomplete] == [0.25]


async def test_group_page_refuses_a_group_whose_member_left(
    monkeypatch: object,
) -> None:
    """A saved task whose family left the benchmark has no page."""
    _patch(monkeypatch)

    with pytest.raises(BenchmarkRevisionNotFound, match=subject.GROUP_UNAVAILABLE):
        await subject.group_page(
            _session(),
            PRINCIPAL,
            _group(),
            _source({}, members=frozenset()),
            None,
            5,
            0,
        )


async def test_group_page_refuses_an_unknown_partition(monkeypatch: object) -> None:
    """A partition id the group no longer has is refused."""
    _patch(monkeypatch)

    with pytest.raises(BenchmarkRevisionNotFound, match=subject.UNKNOWN_PARTITION):
        await subject.group_page(
            _session(_answers("known-partition")),
            PRINCIPAL,
            _group(),
            _source({str(RUN): ("known-partition", "All allowed values combined")}),
            "missing-partition",
            5,
            0,
        )


async def test_comparison_leaderboard_partitions_the_runs_it_read(
    monkeypatch: object,
) -> None:
    """The page's partitions are the runs this benchmark's evidence read."""
    _patch(monkeypatch)

    async def vectors(
        _session: object,
        _benchmark: object,
        _slots: object,
        runs: list[tuple[SimpleNamespace]],
        families: dict[tuple[str, str], str],
    ) -> dict[str, dict[str, list[tuple[int, str]]]]:
        """Revision sets for the runs and families this call names, else none."""
        if ("acme", "one") not in families:
            return {}
        named = {str(row[0].group_id) for row in runs}
        if str(RUN) not in named:
            return {}
        return {run_id: {str(TASK): [(3, "rev")]} for run_id in named}

    monkeypatch.setattr(subject, "_version_vectors", vectors)  # type: ignore[attr-defined]
    page = await subject.comparison_leaderboard(
        _session(),
        _bench(),
        PRINCIPAL,
        _group("separate"),
        None,
        5,
        0,
        include_usage=False,
    )

    assert page.partition_id == SEPARATE
    assert page.partitions[0].label == f"Task v3 · revision set {REVISION}"
    assert page.ignore_task_versions is False
    assert page.benchmark_id == BENCH


@pytest.mark.parametrize(
    ("listed", "partitions", "admitted"),
    [
        (None, {RUN: LATER, EXTRA: LATER}, {RUN, EXTRA}),
        ([RUN], {RUN: LATER, EXTRA: LATER}, {RUN}),
        (None, {RUN: LATER, EXTRA: EARLY}, {RUN}),
    ],
)
async def test_group_page_names_the_runs_its_list_and_partition_admit(
    monkeypatch: object,
    listed: list[UUID] | None,
    partitions: dict[UUID, str],
    admitted: set[UUID],
) -> None:
    """A run off the group's saved list, or in a sibling partition, is not one whose
    failures its board may add (STA-1518)."""
    _patch(monkeypatch)
    answers = _answers(LATER)
    answers["partitions"] = [
        (name, [str(run) for run, held in partitions.items() if held == name], 1, 4)
        for name in sorted(set(partitions.values()))
    ]
    page = await subject.group_page(
        _session(answers),
        PRINCIPAL,
        _group("separate", run_group_ids=listed),
        _source({str(run): (name, name) for run, name in partitions.items()}),
        LATER,
        5,
        0,
    )
    assert page.admitted_runs == {str(run) for run in admitted}
