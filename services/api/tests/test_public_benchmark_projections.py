"""Public listing projections, documents and asks. The rebuild is another ticket."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import public_benchmarks as subject

TASK = UUID("00000000-0000-0000-0000-000000000001")
OTHER = UUID("00000000-0000-0000-0000-000000000002")
FIRST = UUID("00000000-0000-0000-0000-000000000011")
SECOND = UUID("00000000-0000-0000-0000-000000000012")
THIRD = UUID("00000000-0000-0000-0000-000000000013")
BENCH = UUID("00000000-0000-0000-0000-000000000021")
SETTINGS = UUID("00000000-0000-0000-0000-000000000022")
LISTING_ID = UUID("00000000-0000-0000-0000-000000000020")
CONFIG = "sha256:" + "a" * 64
STARTED = datetime(2026, 1, 2, tzinfo=UTC)


def _sql(statement: object) -> str:
    """The statement as Postgres SQL, so a changed clause is visible."""
    return str(statement.compile(dialect=postgresql.dialect()))


def _params(statement: object) -> dict[str, object]:
    """Bound values of one statement, keyed as the compiler names them."""
    return statement.compile(dialect=postgresql.dialect()).params  # type: ignore[attr-defined]


def _uuids(statement: object) -> set[UUID]:
    """Every UUID this statement binds, including each id inside an IN list."""
    found: set[UUID] = set()
    for value in _params(statement).values():
        if isinstance(value, UUID):
            found.add(value)
        elif isinstance(value, (list, tuple, set)):
            found.update(item for item in value if isinstance(item, UUID))
    return found


def _families(statement: object) -> tuple[set[str], set[str]]:
    """Org and name arrays bound into a fingerprint read, in that order."""
    arrays = [value for value in _params(statement).values() if isinstance(value, list)]
    orgs = set(arrays[0]) if arrays else set()
    names = set(arrays[1]) if len(arrays) > 1 else set()
    return orgs, names


def _member(org: str, name: str, ordinal: int, task_id: UUID) -> SimpleNamespace:
    """One saved member with the fields the listing reads."""
    return SimpleNamespace(
        membership=SimpleNamespace(ordinal=ordinal),
        task=SimpleNamespace(org=org, name=name, task_id=task_id),
        graded_trial_count=7,
    )


def _read(task_id: UUID, **changes: object) -> SimpleNamespace:
    """One task read with the fields a stored task row copies."""
    values: dict[str, object] = {
        "task_id": task_id,
        "org": "acme",
        "name": "one",
        "version": 3,
        "title": "One",
        "source_benchmark": "origin/bench",
        "domain": "Software",
        "category": "Coding",
        "qualified_name": "acme/one",
        "domains": [],
        "capabilities": [],
        "environments": [],
    }
    return SimpleNamespace(**(values | changes))


def _term(key: str) -> SimpleNamespace:
    """One taxonomy assignment on a task read."""
    return SimpleNamespace(key=key, primary=True, confidence=0.95)


def _config() -> SimpleNamespace:
    """One leaderboard configuration, named the way the page shows it."""
    return SimpleNamespace(
        model_name="gpt",
        model_quantization=None,
        model_parameters=None,
        model_load_settings=None,
        harness="harbor",
        harness_version="1",
        effective_reasoning_effort="medium",
    )


def _round(**changes: object) -> SimpleNamespace:
    """One summed usage round; callers replace the fields a case clears."""
    values: dict[str, object] = {
        "total_tokens": 10.0,
        "input_tokens": 6.0,
        "cached_input_tokens": 1.0,
        "output_tokens": 4.0,
        "completion_seconds": 8.0,
        "cost_usd": 0.2,
    }
    return SimpleNamespace(**(values | changes))


def _board_row(per_round: SimpleNamespace | None) -> SimpleNamespace:
    """One leaderboard row whose sort columns and public cells are filled."""
    return SimpleNamespace(
        rank=1,
        configuration=_config(),
        mean_score=0.5,
        completed_rounds=2,
        covered_tasks=3,
        task_count=4,
        pass_at_k={"1": 0.25, "5": 0.1},
        unfinished=False,
        usage=SimpleNamespace(per_round=per_round, cost_is_estimated=False),
    )


def _grade(**changes: object) -> SimpleNamespace:
    """One graded run carrying the fields a public row and its labels read."""
    values: dict[str, object] = {
        "job_id": FIRST,
        "task_id": TASK,
        "task_version": 2,
        "evaluation_configurations": [
            SimpleNamespace(
                digest=CONFIG,
                model_provider="openai",
                model_name="gpt",
                model_quantization=None,
                harness="harbor",
                harness_version="1",
                reasoning_effort="medium",
            )
        ],
        "evaluation_configuration_unresolved_count": 0,
        "trial_ids": [FIRST],
        "trial_rewards": {FIRST: 0.2},
        "best_reward": 0.4,
        "started_at": STARTED,
        "finished_at": STARTED + timedelta(seconds=5),
        "submitted_at": STARTED - timedelta(days=1),
        "models": ["openai/gpt"],
        "model_quantization": None,
        "agents": ["harbor"],
        "reasoning_efforts": ["medium"],
        "n_input_tokens": 1,
        "n_output_tokens": 1,
        "n_cache_tokens": None,
        "cost_usd": 1.0,
        "retained_metrics": None,
    }
    return SimpleNamespace(**(values | changes))


def _evidence() -> SimpleNamespace:
    """The best trial's usage, distinct from the run's own totals."""
    return SimpleNamespace(
        n_input_tokens=10,
        n_output_tokens=5,
        n_cache_tokens=None,
        retained_metrics=None,
        cost_usd=2.5,
    )


def _total() -> SimpleNamespace:
    """A server total whose best trial is the evidence row."""
    return SimpleNamespace(
        task_id=TASK,
        configuration_digest=CONFIG,
        best_trial_id=THIRD,
        best_reward=0.9,
        trial_count=4,
        pass_at_k={"1": 0.5},
    )


class _Bound:
    """Async context yielding one fake session, including its begin()."""

    def __init__(self, session: SimpleNamespace) -> None:
        """Remember the session both enters return."""
        self.session = session

    async def __aenter__(self) -> SimpleNamespace:
        """Enter the fake transaction."""
        return self.session

    async def __aexit__(self, *_exc: object) -> bool:
        """Leave the fake transaction without swallowing errors."""
        return False


def _sessions(session: SimpleNamespace) -> object:
    """A session factory around one fake session."""
    session.begin = lambda: _Bound(session)
    return lambda: _Bound(session)


def _record(calls: list[tuple[set[object], dict[str, object]]]) -> object:
    """Capture rebuild asks as owner sets and keyword arguments."""

    def request(_session: object, owners: object, **kwargs: object) -> None:
        """Append one ask."""
        calls.append((set(owners), kwargs))  # type: ignore[arg-type]

    return request


def _chunks() -> dict[int, list[SimpleNamespace]]:
    """Two chunks of different families."""
    return {
        0: [_member("acme", "one", 1, TASK)],
        1: [_member("acme", "two", 51, OTHER)],
    }


async def _prints(
    facts: list[tuple[object, ...]], lenders: list[tuple[object, ...]]
) -> tuple[dict[int, str], list[object]]:
    """Run fingerprints, returning digests and the two statements."""
    calls: list[object] = []

    async def execute(statement: object) -> list[tuple[object, ...]]:
        """Return outcome rows or lender rows for the families this statement names."""
        calls.append(statement)
        orgs, names = _families(statement)
        page = lenders if "custom_benchmarks" in _sql(statement) else facts
        return [row for row in page if str(row[0]) in orgs and str(row[1]) in names]

    session = SimpleNamespace(execute=execute)
    digests = await subject._fingerprints(session, _chunks())
    return digests, calls


async def test_stored_parts_map_each_digest_to_its_part() -> None:
    """A stored row's digest stays under its part name for this listing."""
    seen: list[object] = []

    stored = {LISTING_ID: [("tasks:0", "abc"), ("runs:0", "def")]}

    async def execute(statement: object) -> list[tuple[str, str]]:
        """Parts whose listing id is the one this statement binds."""
        seen.append(statement)
        return [
            pair
            for listing_id, pairs in stored.items()
            if listing_id in _uuids(statement)
            for pair in pairs
        ]

    got = await subject._stored(SimpleNamespace(execute=execute), LISTING_ID)

    assert got == {"tasks:0": "abc", "runs:0": "def"}
    assert LISTING_ID in _uuids(seen[0])


async def test_members_read_the_next_page_until_the_total_is_in_hand(
    monkeypatch: object,
) -> None:
    """A short first page is followed; a page that already holds the total is not."""
    calls: list[tuple[object, UUID, int, int]] = []
    pages = {
        0: ([_member("acme", "one", 1, TASK)], 2),
        1: ([_member("acme", "two", 2, OTHER)], 2),
    }

    async def list_members(
        _session: object,
        principal: object,
        benchmark_id: UUID,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[SimpleNamespace], int]:
        """The page of this benchmark at this offset, and no other benchmark's."""
        calls.append((principal, benchmark_id, limit, offset))
        if benchmark_id != BENCH or principal is not subject.STRANGER:
            return ([], 0)
        page, total = pages.get(offset, ([], 0))
        return (page[:limit], total)

    monkeypatch.setattr(subject, "list_members", list_members)  # type: ignore[attr-defined]
    got = await subject._members(SimpleNamespace(), BENCH)

    assert [member.task.name for member in got] == ["one", "two"]
    assert [call[3] for call in calls] == [0, 1]
    assert calls[0][0] is subject.STRANGER and calls[0][2] == subject._READ_PAGE

    async def one_page(
        _session: object,
        principal: object,
        benchmark_id: UUID,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[SimpleNamespace], int]:
        """The whole membership, only on the first page of this benchmark."""
        calls.append((principal, benchmark_id, limit, offset))
        if offset != 0 or benchmark_id != BENCH or limit < 1:
            return ([], 0)
        return ([_member("acme", "only", 1, TASK)], 1)

    monkeypatch.setattr(subject, "list_members", one_page)  # type: ignore[attr-defined]
    calls.clear()
    once = await subject._members(SimpleNamespace(), BENCH)
    assert [member.task.name for member in once] == ["only"]
    assert len(calls) == 1


async def test_task_documents_name_each_chunk_from_the_source_benchmark(
    monkeypatch: object,
) -> None:
    """Chunk names follow ordinals, and no viewer is used to look up origins."""
    first = _member("acme", "one", 4, TASK)
    second = _member("acme", "two", 51, OTHER)
    principals: list[object] = []

    async def task_reads(
        _session: object, tasks: object, *, principal: object
    ) -> list[SimpleNamespace]:
        """Reads for the task ids this call names, and no others."""
        principals.append(principal)
        catalog = {
            TASK: _read(TASK),
            OTHER: _read(OTHER, name="two", title="Two", source_benchmark=None),
        }
        return [catalog[task.task_id] for task in tasks if task.task_id in catalog]  # type: ignore[attr-defined]

    monkeypatch.setattr(subject, "task_reads", task_reads)  # type: ignore[attr-defined]
    documents, _reads = await subject._task_documents(
        SimpleNamespace(), {0: [first], 1: [second]}
    )

    assert principals == [None]
    assert [document.part for document in documents] == ["tasks:0", "tasks:1"]
    assert documents[0].content == {
        "tasks": [
            {
                "ordinal": 4,
                "org": "acme",
                "name": "one",
                "version": 3,
                "title": "One",
                "benchmark": "bench",
                "domain": "Software",
                "capability": "Coding",
                "graded_trials": 7,
            }
        ]
    }
    assert documents[1].content["tasks"][0]["benchmark"] is None


def test_labels_follow_the_newest_version_of_each_family() -> None:
    """An older version's terms are not the ones the task list shows."""
    older = _read(
        TASK,
        version=1,
        domains=[],
        capabilities=[_term("legacy")],
        environments=[],
    )
    newer = _read(
        TASK,
        version=2,
        domains=[_term("software_computing")],
        capabilities=[],
        environments=[],
    )
    other = _read(
        OTHER,
        version=1,
        name="two",
        qualified_name="acme/two",
        domains=[_term("mathematics")],
    )

    labels = subject._member_labels([other, older, newer])

    assert [(label.task, label.axis, label.term_key) for label in labels] == [
        ("acme/one", "domain", "software_computing"),
        ("acme/two", "domain", "mathematics"),
    ]


async def test_fingerprint_changes_when_a_lender_publication_changes() -> None:
    """Publishing a benchmark that runs a family changes only that family's chunk."""
    published, _calls = await _prints([], [("acme", "one", BENCH, True)])
    hidden, _calls = await _prints([], [("acme", "one", BENCH, False)])

    assert published[0] != hidden[0]
    assert published[1] == hidden[1]


async def test_rebuild_old_run_chunks_even_when_grades_are_unchanged() -> None:
    """The previous listing format pooled teams without public proof."""
    current, _calls = await _prints([], [])
    for number, chunk in _chunks().items():
        places = [f"{row.membership.ordinal}:{row.task.task_id}" for row in chunk]
        previous = subject._digest(sorted([places, ["labels", "2"]]))
        assert current[number] != previous


async def test_fingerprint_moves_every_chunk_when_the_cell_wording_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label change rebuilds stored run chunks whose runs did not move."""
    before, _calls = await _prints([], [])
    monkeypatch.setattr(subject, "LABELS_VERSION", subject.LABELS_VERSION + 1)
    after, _calls = await _prints([], [])

    assert before[0] != after[0]
    assert before[1] != after[1]


def test_shape_digest_follows_the_cell_wording_so_recovery_asks_every_listing() -> None:
    """A listing with no new runs is asked at deployment once its cell wording moves."""
    without_labels = subject._digest(
        [
            subject._bare(model.model_json_schema(mode="serialization"))
            for model in (
                subject.PublicLeaderboard,
                subject.PublicAnalysis,
                subject.PublicMeasures,
                subject.PublicByTask,
            )
        ]
        + [
            [subject._FINE, subject._DIGITS, subject._NOISE],
            [subject.BYTASK, subject.CHUNK],
            list(subject.MEASURED),
            "full_rounds",
        ]
    )

    assert without_labels != subject._SHAPE_DIGEST


async def test_fingerprint_follows_outcome_facts_and_not_job_config() -> None:
    """A chunk's digest moves when an outcome fact does, and job config is not one."""
    quiet, _calls = await _prints([], [])
    moved, calls = await _prints([("acme", "one", "job", "succeeded")], [])
    outcome = next(
        statement for statement in calls if "trial_outcomes" in _sql(statement)
    )
    columns = [column.key for column in outcome.selected_columns]  # type: ignore[attr-defined]

    assert moved[0] != quiet[0]
    assert moved[1] == quiet[1]
    assert "harbor_job_config" not in columns
    assert "status" in columns


async def test_graded_runs_follow_only_tasks_with_another_page(
    monkeypatch: object,
) -> None:
    """A task whose page says it is finished is not read again."""
    calls: list[tuple[list[UUID], int]] = []

    async def list_graded(
        _session: object,
        principal: object,
        *,
        task_ids: list[UUID],
        limit: int,
        offset: int,
    ) -> dict[UUID, tuple[list[str], bool]]:
        """Pages of the asked tasks at this offset; another size is empty."""
        calls.append((list(task_ids), offset))
        if principal is not subject.STRANGER or limit != subject._READ_PAGE:
            return {}
        pages = {
            0: {TASK: (["one"], True), OTHER: (["only"], False)},
            subject._READ_PAGE: {TASK: (["two"], False)},
        }
        page = pages.get(offset, {})
        return {task_id: page[task_id] for task_id in task_ids if task_id in page}

    monkeypatch.setattr(subject, "list_graded_runs_by_tasks", list_graded)  # type: ignore[attr-defined]
    got = await subject._graded_runs(SimpleNamespace(), [TASK, OTHER, THIRD])

    assert got == {TASK: ["one", "two"], OTHER: ["only"], THIRD: []}
    assert calls == [([TASK, OTHER, THIRD], 0), ([TASK], subject._READ_PAGE)]


def test_grouped_public_run_uses_the_best_trial_usage() -> None:
    """A grouped row's tokens and cost come from the best trial, not the newest run."""
    group = subject._RunGroup([_grade(), _grade(job_id=SECOND)], _total())
    row = subject._public_run(group, 4, {THIRD: _evidence()})

    assert row.ordinal == 4
    assert row.grouped is True
    assert row.trials == 4
    assert row.best_grade == 0.9
    assert row.pass_at_k == {"1": 0.5}
    assert row.tokens == "15 total"
    assert row.cost == "$2.50"
    assert row.elapsed_seconds == 5
    assert row.ran_at == STARTED


def test_public_run_without_trials_keeps_the_run_grade() -> None:
    """A single run with no trials shows its own grade and its own usage."""
    group = subject._RunGroup(
        [_grade(trial_ids=[], trial_rewards={}, best_reward=0.4)], None
    )
    row = subject._public_run(group, 1, {})

    assert row.grouped is False
    assert row.trials == 0
    assert row.best_grade == 0.4
    assert row.pass_at_k == {}
    assert row.tokens == "2 total"
    assert row.cost == "$1.00"


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("excluded", ["same", "extra-seat", "unresolved"])
async def test_unproven_trials_stay_individual_even_in_a_mixed_run(
    monkeypatch: pytest.MonkeyPatch, stored: bool, excluded: str
) -> None:
    """The raw 1.0 stays in history without winning the pooled grade or pass@k."""
    from unittest.mock import AsyncMock

    from test_team_ingest_and_rubrics import _team_payload

    from ge_api.schemas import RunRead
    from ge_api.services import run_totals
    from ge_api.services.evaluation_config import TeamScoring, evaluate_configuration
    from ge_api.services.runs import public_evaluation_configuration
    from ge_core.models.market import CredentialSource

    model = "anthropic/claude-haiku-5-5"
    lead = {"cli": "claude", "model": model}
    seats = {"lead": lead}
    qualified = evaluate_configuration(
        _team_payload(trial_id=SECOND, seats=seats),
        team_seats=seats,
        team_scoring=TeamScoring(None, {}, {"lead": model}),
        credential_source=CredentialSource.BYO_API_KEY,
    )
    assert isinstance(qualified, tuple)
    record, digest = qualified
    config = public_evaluation_configuration(digest, record)
    assert config is not None
    raw = evaluate_configuration(
        _team_payload(trial_id=FIRST, seats=seats),
        team_seats=seats | ({"helper": lead} if excluded == "extra-seat" else {}),
        team_scoring=TeamScoring(None, {}, {}),
        credential_source=CredentialSource.BYO_API_KEY,
    )
    assert isinstance(raw, tuple)
    other, stamp = raw if excluded != "unresolved" else (None, None)
    rejected = public_evaluation_configuration(stamp, other)
    mixed = [config]
    if rejected and rejected.digest != config.digest:
        mixed.append(rejected)
    runs = [
        RunRead.model_construct(
            **vars(
                _grade(
                    trial_ids=[FIRST, SECOND],
                    trial_rewards={FIRST: 1.0, SECOND: 0.4},
                    best_reward=1.0,
                    evaluation_configurations=mixed,
                    evaluation_configuration_unresolved_count=int(rejected is None),
                )
            )
        ),
        RunRead.model_construct(
            **vars(
                _grade(
                    job_id=THIRD,
                    trial_ids=[THIRD],
                    trial_rewards={THIRD: 0.7},
                    best_reward=0.7,
                    evaluation_configurations=[config],
                )
            )
        ),
    ]
    session = AsyncMock()
    session.scalars.return_value = [FIRST]
    session.execute.side_effect = [
        [(TASK, digest, record, 2, 2, 0, 0.7, THIRD)] if stored else [],
        [(FIRST, stamp, other), (SECOND, digest, record)],
    ]
    monkeypatch.setattr(run_totals, "family_states", AsyncMock(return_value={}))
    monkeypatch.setattr(run_totals, "_grade_counts", AsyncMock(return_value={}))
    totals = (
        await run_totals.task_run_totals(
            session, subject.STRANGER, {TASK: runs}, public_listing=True
        )
    )[TASK]
    groups = subject._groups(runs, totals)
    rows = [subject._public_run(group, 1, {}) for group in groups]
    assert sorted((r.trials, r.best_grade, r.grouped, r.pass_at_k) for r in rows) == [
        (1, 1.0, False, {}),
        (2, 0.7, True, {"1": 0.0, "2": 0.0} if stored else {}),
    ]
    assert {subject._best(group)[0] for group in groups} == {FIRST, THIRD}
    individual = next(g.members[0] for g in groups if g.members[0].trial_ids == [FIRST])
    assert individual.evaluation_configurations == ([rejected] if rejected else [])
    assert individual.evaluation_configuration_unresolved_count == int(rejected is None)
    if rejected is None:
        split = next(row for row in rows if not row.grouped)
        assert (split.model, split.harness, split.reasoning) == ("—", "—", "—")


async def test_public_run_chunk_requires_proof_before_tallying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unqualified pair without a trusted total remains two individual grades."""
    from typing import cast
    from unittest.mock import AsyncMock

    from ge_api.schemas import RunRead
    from ge_api.services import run_totals
    from ge_api.services.custom_benchmarks import MemberRow

    session = AsyncMock()
    session.execute.return_value = []
    session.scalars.return_value = [FIRST, SECOND]
    monkeypatch.setattr(run_totals, "family_states", AsyncMock(return_value={}))
    monkeypatch.setattr(run_totals, "_grade_counts", AsyncMock(return_value={}))
    reads = [
        RunRead.model_construct(
            **vars(
                _grade(
                    job_id=key,
                    trial_ids=[key],
                    trial_rewards={key: reward},
                    best_reward=reward,
                    task_org="acme",
                    task_name="one",
                )
            )
        )
        for key, reward in [(FIRST, 1.0), (SECOND, 0.4)]
    ]
    monkeypatch.setattr(subject, "_graded_runs", AsyncMock(return_value={TASK: reads}))
    monkeypatch.setattr(subject, "run_read", lambda row, _principal: row)
    monkeypatch.setattr(subject, "read_trial_summaries", AsyncMock(return_value={}))
    member = cast(MemberRow, _member("acme", "one", 1, TASK))
    chunk = await subject._run_chunk(session, [member])
    assert [(r.trials, r.best_grade, r.pass_at_k) for r in chunk.runs] == [
        (1, 1.0, {}),
        (1, 0.4, {}),
    ]
    aggregate = session.execute.await_args.args[0]
    assert "team_public" in _params(aggregate.whereclause).values()
    assert (
        "team_public"
        in _params(session.scalars.await_args.args[0].whereclause).values()
    )


async def test_run_chunk_asks_evidence_only_for_a_best_trial(
    monkeypatch: object,
) -> None:
    """Evidence is read for the server's best trial, in member order."""
    asked: list[list[UUID]] = []

    async def graded(
        _session: object, task_ids: list[UUID]
    ) -> dict[UUID, list[object]]:
        """Graded runs of the asked tasks: one provable, one with no best trial."""
        catalog = {
            TASK: [_grade()],
            OTHER: [
                _grade(
                    job_id=SECOND,
                    task_id=OTHER,
                    evaluation_configuration_unresolved_count=1,
                    trial_ids=[],
                    best_reward=0.4,
                )
            ],
        }
        return {task_id: catalog[task_id] for task_id in task_ids if task_id in catalog}

    async def totals(
        _session: object,
        principal: object,
        reads: dict[UUID, list[object]],
        *,
        public_listing: bool,
    ) -> dict[UUID, SimpleNamespace]:
        """A total for each asked task, or none for another reader."""
        assert public_listing
        if principal is not subject.STRANGER:
            return {
                task_id: SimpleNamespace(
                    configurations=[], individual_trials=frozenset()
                )
                for task_id in reads
            }
        return {
            task_id: SimpleNamespace(
                configurations=[_total()], individual_trials=frozenset()
            )
            for task_id in reads
        }

    async def evidence(
        _session: object, trial_ids: list[UUID], principal: object
    ) -> dict[UUID, SimpleNamespace]:
        """Usage for the asked trials this stranger can see, and no others."""
        asked.append(list(trial_ids))
        if principal is not subject.STRANGER:
            return {}
        return {trial_id: _evidence() for trial_id in trial_ids if trial_id == THIRD}

    monkeypatch.setattr(subject, "_graded_runs", graded)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "run_read", lambda row, _principal: row)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "task_run_totals", totals)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "read_trial_summaries", evidence)  # type: ignore[attr-defined]
    chunk = await subject._run_chunk(
        SimpleNamespace(),
        [_member("acme", "one", 1, TASK), _member("acme", "two", 51, OTHER)],
    )

    assert asked == [[THIRD]]
    assert [run.ordinal for run in chunk.runs] == [1, 51]
    assert chunk.runs[0].tokens == "15 total"
    assert chunk.runs[1].best_grade == 0.4


def test_leaderboard_row_leaves_an_unsummed_round_empty() -> None:
    """Missing per-round usage is null, not zero."""
    row = subject._public_row(_board_row(None))

    assert row.model == "gpt"
    assert row.harness == "harbor / 1"
    assert row.reasoning == "medium"
    assert row.tokens_per_round is None
    assert row.input_tokens_per_round is None
    assert row.output_tokens_per_round is None
    assert row.cost_per_round is None
    assert row.pass_at_1 == 0.25
    assert row.unfinished is False


def test_leaderboard_row_copies_the_summed_round() -> None:
    """Each per-round figure is copied from that figure, not a neighbor."""
    row = subject._public_row(_board_row(_round()))

    assert row.tokens_per_round == 10
    assert row.input_tokens_per_round == 6
    assert row.cached_tokens_per_round == 1
    assert row.output_tokens_per_round == 4
    assert row.completion_seconds_per_round == 8
    assert row.cost_per_round == 0.2
    assert row.cost_estimated is False


async def _owned(
    _session: object, principal: object, benchmark_id: UUID, *, edit: bool
) -> SimpleNamespace:
    """The benchmark when this stranger is reading it, otherwise nothing to own."""
    if principal is subject.STRANGER and edit is False and benchmark_id == BENCH:
        return SimpleNamespace(name="Bench")
    return SimpleNamespace(name="other")


async def _get_settings(_model: object, ident: UUID) -> SimpleNamespace | None:
    """The setup row for this id, or none when the listing names another."""
    if ident != SETTINGS:
        return None
    return SimpleNamespace(kind="custom")


async def test_stranger_items_skip_the_page_when_there_are_no_groups(
    monkeypatch: object,
) -> None:
    """An empty setup does not read a leaderboard page."""

    async def context(_session: object, _owner: object) -> SimpleNamespace:
        """A setup with no groups."""
        return SimpleNamespace(groups=[])

    async def page(*_args: object, **_kwargs: object) -> SimpleNamespace:
        """A page that would leak if the empty setup still read it."""
        return SimpleNamespace(items=["leak"])

    monkeypatch.setattr(subject, "load_owned", _owned)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "model_group_context", context)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "model_group_page", page)  # type: ignore[attr-defined]
    listing = SimpleNamespace(benchmark_id=BENCH, settings_id=SETTINGS)

    assert (
        await subject._stranger_items(SimpleNamespace(get=_get_settings), listing) == []
    )


async def test_stranger_items_return_the_live_page(
    monkeypatch: object,
) -> None:
    """The stranger's page is the setup's groups, read live."""
    seen: list[object] = []
    kwargs: list[dict[str, object]] = []

    async def context(_session: object, owner: object) -> SimpleNamespace:
        """One group for the stranger's benchmark, and none for another reader."""
        seen.append(owner)
        if owner.principal is subject.STRANGER and owner.owner_id == BENCH:  # type: ignore[attr-defined]
            return SimpleNamespace(groups=[object()])
        return SimpleNamespace(groups=[])

    async def page(
        _session: object, _context: object, **got: object
    ) -> SimpleNamespace:
        """The live page when asked that way; a prepared read is empty."""
        kwargs.append(got)
        if got.get("use_prepared") is False and got.get("limit") == 1:
            return SimpleNamespace(items=["row"])
        return SimpleNamespace(items=[])

    monkeypatch.setattr(subject, "load_owned", _owned)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "model_group_context", context)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "model_group_page", page)  # type: ignore[attr-defined]
    listing = SimpleNamespace(benchmark_id=BENCH, settings_id=SETTINGS)
    got = await subject._stranger_items(SimpleNamespace(get=_get_settings), listing)

    assert got == ["row"]
    assert kwargs == [{"limit": 1, "use_prepared": False}]
    owner = seen[0]
    assert owner.principal is subject.STRANGER  # type: ignore[attr-defined]
    assert owner.kind == "custom"  # type: ignore[attr-defined]
    assert owner.owner_id == BENCH  # type: ignore[attr-defined]


def test_leaderboard_drops_orders_the_page_does_not_show() -> None:
    """pass@1 stays; a higher k the rows estimated is not an order the page offers."""
    board = subject._leaderboard([_board_row(_round())], "Bench", 4)

    assert board.name == "Bench"
    assert board.task_count == 4
    assert board.rows[0].model == "gpt"
    assert "pass@1:asc" in board.orders
    assert "pass@5:asc" not in board.orders
    assert "rank:asc" in board.orders


def _sectors(capability: bool) -> dict[str, object]:
    """Sector input with one known domain, one unknown term, and one pair."""
    axes: list[dict[str, object]] = [
        {
            "axis": "domain",
            "unlabelled": 2,
            "terms": [
                {
                    "key": "software_computing",
                    "tasks": 6,
                    "task_keys": ["acme/one"],
                    "thin": False,
                },
                {
                    "key": "not-a-term",
                    "tasks": 1,
                    "task_keys": ["acme/two"],
                    "thin": True,
                },
            ],
            "cells": [
                {
                    "key": "reward",
                    "term": "software_computing",
                    "config": "g1",
                    "mean": 1.23456,
                    "n_tasks": 3,
                },
                {
                    "key": "other",
                    "term": "software_computing",
                    "config": "g1",
                    "mean": 9,
                    "n_tasks": 9,
                },
                {
                    "key": "reward",
                    "term": "not-a-term",
                    "config": "g2",
                    "mean": 0.25,
                    "n_tasks": 1,
                },
            ],
        }
    ]
    if capability:
        axes.append(
            {
                "axis": "capability",
                "terms": [
                    {
                        "key": "coding_software_maintenance",
                        "tasks": 4,
                        "task_keys": ["acme/one"],
                        "thin": False,
                    }
                ],
                "cells": [
                    {
                        "key": "reward",
                        "term": "coding_software_maintenance",
                        "config": "g1",
                        "mean": 0.5,
                        "n_tasks": 4,
                    }
                ],
            }
        )
    return {
        "axes": axes,
        "cross": [
            {
                "domain": "software_computing",
                "capability": "coding_software_maintenance",
                "tasks": 5,
                "cells": [{"config": "g1", "mean": 0.5, "n_tasks": 3}],
            }
        ],
    }


def test_analysis_is_absent_without_a_domain_axis() -> None:
    """A sector section with no domain axis stores no analysis."""
    sectors = {"axes": [{"axis": "capability", "terms": [], "cells": []}], "cross": []}

    assert subject._analysis(sectors, ["g1"], []) is None


def test_analysis_aligns_means_and_words_an_unknown_term_as_itself() -> None:
    """Means follow model order, a thin term stays, and an unknown key labels itself."""
    analysis = subject._analysis(_sectors(True), ["g1", "g2"], [_board_row(_round())])

    assert analysis is not None
    assert analysis.unlabelled == 2
    assert [sector.key for sector in analysis.domains] == [
        "software_computing",
        "not-a-term",
    ]
    assert analysis.domains[1].thin is True
    assert analysis.domains[0].means[0] is not None
    assert analysis.domains[0].means[0].mean == 1.2346
    assert analysis.domains[0].means[0].scored == 3
    assert analysis.domains[0].means[1] is None
    assert analysis.terms.domain["software_computing"].label == "Software & Computing"
    assert analysis.terms.domain["not-a-term"].label == "not-a-term"
    assert analysis.terms.domain["not-a-term"].definition == ""
    assert analysis.pairs[0].means[1] is None
    assert analysis.pairs[0].means[0] is not None
    assert analysis.pairs[0].means[0].mean == 0.5
    assert analysis.models[0].model == "gpt"
    assert analysis.models[0].unfinished is False


def test_analysis_words_pair_capabilities_when_the_axis_is_absent() -> None:
    """A pair still names its capability when the section has no capability axis."""
    analysis = subject._analysis(_sectors(False), ["g1"], [_board_row(_round())])

    assert analysis is not None
    assert analysis.capabilities == []
    assert (
        analysis.terms.capability["coding_software_maintenance"].label
        == "Coding & Software Maintenance"
    )


def test_small_figures_keep_digits_and_zero_has_no_sign() -> None:
    """A tiny nonzero figure keeps significant digits, and a signed zero does not."""
    assert subject._figure(1.23456789e-5) == 1.23457e-05
    assert subject._figure(-1.23456789e-5) == -1.23457e-05
    assert subject._figure(1.23456) == 1.2346
    assert subject._figure(0.0) == 0.0
    assert subject._figure(-0.0) == 0.0
    assert subject._rounded(None) is None
    assert subject._rounded(1.23456) == 1.2346


def test_measures_leave_an_unrecorded_figure_null() -> None:
    """A measure nobody recorded is null, and another config's rounds stay out."""
    measures = subject._measures(
        [
            {
                "config": "g1",
                "key": "reward",
                "value": 1.5,
                "n": 4,
                "median": 1.23456,
            }
        ],
        [
            {"config": "g1", "key": "1", "total": 1.23456, "tasks": 4},
            {"config": "g2", "key": "1", "total": 9, "tasks": 1},
        ],
        ["g1"],
        ["shown"],
        [_board_row(_round())],
    )
    row = measures.rows[0]
    by_key = {measure.key: measure for measure in row.measures}

    assert row.group == "shown"
    assert row.scored == 3
    assert row.model == "gpt"
    assert by_key["reward"].value == 1.5
    assert by_key["reward"].tasks == 4
    assert by_key["reward"].median == 1.2346
    assert by_key["wall_seconds"].value is None
    assert by_key["wall_seconds"].tasks == 0
    assert by_key["wall_seconds"].median is None
    assert [(item.key, item.total, item.tasks) for item in row.rounds] == [
        ("1", 1.2346, 4)
    ]


def test_by_task_keeps_a_chunk_when_a_measure_has_no_tasks() -> None:
    """Every measured key has a chunk, including one no task recorded."""
    parts = subject._by_task([], ["g1"], ["shown"], [_member("acme", "one", 1, TASK)])

    for key in subject.MEASURED:
        part = parts[f"bytask:{key}:0"]
        assert part.groups == ["shown"]
        assert part.tasks == []


def test_by_task_orders_scored_tasks_and_splits_after_fifty() -> None:
    """Scored tasks sort by org and name, and the fifty-first starts the next chunk."""
    members = [_member("zzz", "none", 0, THIRD)]
    cells = []
    for index in range(50, -1, -1):
        name = f"t{index:02d}"
        members.append(_member("acme", name, index, UUID(int=index + 1)))
        cells.append(
            {
                "key": "reward",
                "task": f"acme/{name}",
                "config": "g1",
                "mean": 1.23456,
                "n": 2,
            }
        )
    parts = subject._by_task(cells, ["g1", "g2"], ["shown"], members)
    first, second = parts["bytask:reward:0"], parts["bytask:reward:1"]

    assert [task.name for task in first.tasks] == [
        f"t{index:02d}" for index in range(50)
    ]
    assert [task.name for task in second.tasks] == ["t50"]
    assert "none" not in {task.name for task in first.tasks + second.tasks}
    assert first.tasks[0].means == [1.2346, None]
    assert first.tasks[0].n == [2, 0]
    assert first.groups == ["shown"]
    assert parts["bytask:wall_seconds:0"].tasks == []


def test_analysis_source_changes_with_the_leaderboard_and_the_labels() -> None:
    """The digest moves when the leaderboard text or a label does."""
    one = subject._Label("acme/one", "domain", "software_computing", True, 0.9)
    two = subject._Label("acme/two", "domain", "mathematics", False, 0.2)

    assert subject._analysis_source("board-a", [one]) != subject._analysis_source(
        "board-b", [one]
    )
    assert subject._analysis_source("board-a", [one, two]) != subject._analysis_source(
        "board-a", [two, one]
    )


async def test_store_status_inserts_the_flags_without_overwriting() -> None:
    """The status part is inserted once; a later pass does not write over it."""
    seen: list[object] = []

    async def execute(statement: object) -> None:
        """Record the insert."""
        seen.append(statement)

    listing = SimpleNamespace(listing_id=LISTING_ID, settings_id=SETTINGS)
    await subject._store_status(SimpleNamespace(execute=execute), listing)
    sql = _sql(seen[0])
    params = seen[0].compile(dialect=postgresql.dialect()).params  # type: ignore[attr-defined]

    assert "ON CONFLICT" in sql and "DO NOTHING" in sql
    assert "DO UPDATE" not in sql
    assert "scores_updating" in sql and "scores_stale" in sql
    assert params["digest"] == "flag"
    assert params["part"] == subject.STATUS
    assert params["listing_id"] == LISTING_ID
    assert params["settings_id_1"] == SETTINGS
    assert params["coalesce_1"] is False and params["coalesce_2"] is False


async def test_refresh_listed_skips_a_benchmark_with_no_listing(
    monkeypatch: object,
) -> None:
    """A benchmark that is not listed is not refreshed."""
    called: list[object] = []

    async def refresh(_session: object, listing: object) -> None:
        """Record a refresh that should not happen."""
        called.append(listing)

    listed: dict[UUID, SimpleNamespace] = {}

    async def scalar(statement: object) -> SimpleNamespace | None:
        """The listing whose benchmark id this statement binds, or none."""
        for benchmark_id, row in listed.items():
            if benchmark_id in _uuids(statement):
                return row
        return None

    monkeypatch.setattr(subject, "refresh_listing", refresh)  # type: ignore[attr-defined]
    session = SimpleNamespace(scalar=scalar)
    await subject.refresh_listed(_sessions(session), BENCH)

    assert called == []


async def test_refresh_listed_refreshes_the_locked_listing(
    monkeypatch: object,
) -> None:
    """The listing row is locked for key share, then refreshed."""
    listing = SimpleNamespace(listing_id=LISTING_ID)
    called: list[object] = []
    seen: list[object] = []

    async def refresh(_session: object, found: object) -> None:
        """Record the listing that was refreshed."""
        called.append(found)

    listed = {BENCH: listing}

    async def scalar(statement: object) -> SimpleNamespace | None:
        """The listing whose benchmark id this statement binds."""
        seen.append(statement)
        for benchmark_id, row in listed.items():
            if benchmark_id in _uuids(statement):
                return row
        return None

    monkeypatch.setattr(subject, "refresh_listing", refresh)  # type: ignore[attr-defined]
    session = SimpleNamespace(scalar=scalar)
    await subject.refresh_listed(_sessions(session), BENCH)

    assert called == [listing]
    assert "FOR NO KEY UPDATE" in _sql(seen[0])


async def test_unsourced_listings_are_asked_with_the_recovery_cause(
    monkeypatch: object,
) -> None:
    """Listings missing a sourced digest are asked once each, as recovery."""
    calls: list[tuple[set[object], dict[str, object]]] = []
    seen: list[object] = []

    async def scalars(statement: object) -> list[UUID]:
        """Listings the recovery predicate selects, and none for another predicate."""
        seen.append(statement)
        values = set(_params(statement).values())
        needed = {"leaderboard", "analysis", "measures", "shape", subject._SHAPE_DIGEST}
        if needed <= values:
            return [BENCH, OTHER]
        return []

    monkeypatch.setattr(subject, "request_rebuilds", _record(calls))  # type: ignore[attr-defined]
    session = SimpleNamespace(scalars=scalars)
    count = await subject.ask_unsourced_listings(_sessions(session))
    sql = _sql(seen[0])

    params = seen[0].compile(dialect=postgresql.dialect()).params  # type: ignore[attr-defined]
    assert count == 2
    assert calls == [
        (
            {(subject.LISTING, BENCH), (subject.LISTING, OTHER)},
            {"cause": "listing_recovery"},
        )
    ]
    assert "source_digests" in sql
    assert set(params.values()) >= {"leaderboard", "analysis", "measures", "shape"}
    assert subject._SHAPE_DIGEST in params.values()


async def test_behind_listings_are_start_pass_owners() -> None:
    """A listing that is behind is returned as a listing owner, not a bare id."""
    seen: list[object] = []

    async def scalars(statement: object) -> list[UUID]:
        """Benchmarks the behind predicate selects, else none."""
        seen.append(statement)
        sql = _sql(statement)
        if (
            "refreshed_at IS NULL" in sql
            and "computed_at > public_benchmarks.refreshed_at" in sql
        ):
            return [BENCH, OTHER]
        return []

    got = await subject.behind_listings(SimpleNamespace(scalars=scalars))
    sql = _sql(seen[0])

    assert got == {(subject.LISTING, BENCH), (subject.LISTING, OTHER)}
    assert "refreshed_at" in sql and "computed_at" in sql


async def test_ask_pass_listing_asks_only_a_listed_benchmark(
    monkeypatch: object,
) -> None:
    """A pass asks for the listing only when the benchmark has one."""
    calls: list[tuple[set[object], dict[str, object]]] = []
    monkeypatch.setattr(subject, "request_rebuilds", _record(calls))  # type: ignore[attr-defined]

    listed: set[UUID] = set()

    async def scalar(statement: object) -> UUID | None:
        """The bound benchmark id when that benchmark is listed."""
        found = [item for item in _uuids(statement) if item in listed]
        return found[0] if found else None

    session = SimpleNamespace(scalar=scalar)
    await subject.ask_pass_listing(_sessions(session), BENCH)
    assert calls == []

    listed.add(BENCH)
    await subject.ask_pass_listing(_sessions(session), BENCH)
    assert calls == [({(subject.LISTING, BENCH)}, {"cause": "listing_pass"})]


async def test_ask_setup_listing_skips_the_gap_only_on_a_final_board(
    monkeypatch: object,
) -> None:
    """A final board skips the gap; a board that leaves a mark does not."""
    calls: list[tuple[set[object], dict[str, object]]] = []
    monkeypatch.setattr(subject, "request_rebuilds", _record(calls))  # type: ignore[attr-defined]

    by_setup = {SETTINGS: [BENCH]}

    async def scalars(statement: object) -> list[UUID]:
        """Listings whose setup id is bound, and none for another setup."""
        found: list[UUID] = []
        for setup_id, benchmarks in by_setup.items():
            if setup_id in _uuids(statement):
                found.extend(benchmarks)
        return found

    session = SimpleNamespace(scalars=scalars)
    await subject.ask_setup_listing(session, SETTINGS, final=True)
    await subject.ask_setup_listing(session, SETTINGS, final=False)

    assert calls == [
        (
            {(subject.LISTING, BENCH)},
            {"run_finished": True, "cause": "listing_setup"},
        ),
        (
            {(subject.LISTING, BENCH)},
            {"run_finished": False, "cause": "listing_setup"},
        ),
    ]


def _frame(
    *owners: tuple[str, UUID], finished: set[UUID] | None = None
) -> SimpleNamespace:
    """One rebuild frame of benchmark owners, some of whose runs have ended."""
    done = finished or set()
    return SimpleNamespace(
        owners=set(owners),
        run_finished={("benchmark", owner) for owner in done},
    )


def _commit(
    monkeypatch: object,
    *,
    session: object,
    nested: bool,
    frame: SimpleNamespace,
    listed: list[UUID],
) -> list[tuple[set[object], dict[str, object]]]:
    """Run the commit listener against one fake sync session."""
    calls: list[tuple[set[object], dict[str, object]]] = []

    class _Sync:
        """The sync session the listener checks for a savepoint."""

        def in_nested_transaction(self) -> bool:
            """Report whether this commit is a savepoint release."""
            return nested

    monkeypatch.setattr(subject, "async_session", lambda _sync: session)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "root_rebuild_frame", lambda _sync: frame)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "await_only", lambda value: value)  # type: ignore[attr-defined]
    monkeypatch.setattr(subject, "request_rebuilds", _record(calls))  # type: ignore[attr-defined]

    def scalars(statement: object) -> list[UUID]:
        """Listed benchmarks that this statement's filter actually names."""
        asked = _uuids(statement)
        return [item for item in listed if item in asked]

    if session is not None:
        session.scalars = scalars  # type: ignore[attr-defined]
    subject.ask_listings_on_commit(_Sync())
    return calls


def test_commit_listener_skips_a_savepoint(monkeypatch: object) -> None:
    """A savepoint release does not ask, even when the frame holds a benchmark."""
    frame = _frame(("benchmark", BENCH), finished={BENCH})
    calls = _commit(
        monkeypatch,
        session=SimpleNamespace(),
        nested=True,
        frame=frame,
        listed=[BENCH],
    )

    assert calls == []


def test_commit_listener_skips_a_session_that_is_not_async(
    monkeypatch: object,
) -> None:
    """A commit with no async session does not ask."""
    calls = _commit(
        monkeypatch,
        session=None,
        nested=False,
        frame=_frame(("benchmark", BENCH)),
        listed=[BENCH],
    )

    assert calls == []


def test_commit_listener_ignores_a_commit_that_asks_no_benchmark(
    monkeypatch: object,
) -> None:
    """Listing owners alone do not ask another listing refresh."""
    calls = _commit(
        monkeypatch,
        session=SimpleNamespace(),
        nested=False,
        frame=_frame((subject.LISTING, BENCH)),
        listed=[BENCH],
    )

    assert calls == []


def test_commit_listener_asks_a_finished_run_past_the_gap(
    monkeypatch: object,
) -> None:
    """A run that ended skips the gap; another asked benchmark waits it out."""
    calls = _commit(
        monkeypatch,
        session=SimpleNamespace(),
        nested=False,
        frame=_frame(("benchmark", BENCH), ("benchmark", OTHER), finished={BENCH}),
        listed=[BENCH, OTHER],
    )

    assert calls == [
        ({(subject.LISTING, BENCH)}, {"run_finished": True, "cause": "listing_commit"}),
        ({(subject.LISTING, OTHER)}, {"cause": "listing_commit"}),
    ]
