"""Full-round eligibility, Dataset ungraded pre-filtering, label isolation, public
positional alignment, and I2 backfill markers for Analyze boards (STA-867)."""

from __future__ import annotations

from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import AnalyzeGroupStats
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
)
from ge_api.services import analyze_parts, analyze_stats, public_benchmarks
from ge_api.services.analyze_cells import board_inputs
from ge_api.services.analyze_stats import (
    BOARD_SECTIONS,
    BoardSource,
    _document,
    _failed_attempts,
    _item_keys,
    _keep_page,
    _selection,
    _stored_measures,
    backfill_board_sections,
    page_selection,
)
from ge_api.services.dataset_leaderboard import community_scope, creator_scope
from ge_api.services.effective_effort import DEFAULT_EFFORT_LABEL
from ge_api.services.evaluation_config import PROVIDER_DEFAULT
from ge_api.services.leaderboard_evidence_parts import restore_evidence, split_evidence
from ge_api.services.leaderboard_groups import (
    merge_original_configurations,
    private_group_scope,
)
from ge_api.services.leaderboard_model_groups import _model_rows
from ge_api.services.leaderboard_scoring import (
    ScoredConfiguration,
    leaderboard_row,
)
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TaxonomyAxis

BENCHMARK_ID = UUID("00000000-0000-0000-0000-000000000010")
DATASET_ID = UUID("00000000-0000-0000-0000-000000000020")
SETTINGS_ID = UUID("00000000-0000-0000-0000-000000000030")
GROUP_ID_1 = UUID("00000000-0000-0000-0000-000000000100")
GROUP_ID_2 = UUID("00000000-0000-0000-0000-000000000200")
T1 = UUID("00000000-0000-0000-0000-000000000001")
T2 = UUID("00000000-0000-0000-0000-000000000002")
T3 = UUID("00000000-0000-0000-0000-000000000003")
TASK_KEYS = [str(T1), str(T2), str(T3)]
POOL_R1 = UUID("10000000-0000-0000-0000-000000000001")
POOL_R2 = UUID("10000000-0000-0000-0000-000000000002")
JOB_R1 = UUID("20000000-0000-0000-0000-000000000001")
JOB_R2 = UUID("20000000-0000-0000-0000-000000000002")
STD_DIGEST = "sha256:" + "a" * 64
ALT_DIGEST = "sha256:" + "b" * 64
THIRD_DIGEST = "sha256:" + "c" * 64
OWNER = Principal(user_id="user-owner", role=Role.CONTRIBUTOR)
STRANGER = public_benchmarks.STRANGER


def _cfg_doc(
    *,
    harness: str = "codex",
    harness_version: str = "1.0.0",
    effort: str = "high",
) -> dict[str, Any]:
    """Minimal production-shaped evaluation config document for fixtures."""
    return {
        "model_provider": "openai",
        "model_name": "model-a",
        "harness": harness,
        "harness_version": harness_version,
        "reasoning_effort": effort,
        "agent_options": {},
    }


def _sample(
    task: UUID,
    trial_num: int,
    *,
    digest: str = STD_DIGEST,
    pool: UUID | str = POOL_R1,
    job: UUID = JOB_R1,
    sample_round: int = 1,
    reward: float = 1.0,
    included: bool = True,
    task_version: int | None = 1,
    harness: str = "codex",
    harness_version: str = "1.0.0",
    effort: str = "high",
    include_executed_version: bool = True,
) -> dict[str, Any]:
    """One `score_samples` row dict matching production column names."""
    row: dict[str, Any] = {
        "config_key": digest,
        "config_digest": digest,
        "original_config_digest": digest,
        "config": _cfg_doc(
            harness=harness, harness_version=harness_version, effort=effort
        ),
        "task_key": str(task),
        "executed_task_id": task,
        "task_digest": f"sha256:{str(task.int) * 64}"[:71],
        "task_name": f"task-{task.int}",
        "trial_id": UUID(f"50000000-0000-0000-0000-{trial_num:012d}"),
        "root_trial_id": UUID(f"50000000-0000-0000-0000-{trial_num:012d}"),
        "job_id": job,
        "round_pool": str(pool),
        "sample_round": sample_round,
        "reward": reward,
        "solved": reward >= 1.0,
        "included": included,
    }
    if include_executed_version:
        row["executed_version"] = task_version
    else:
        row["task_version"] = 0
    return row


def _scored(
    samples: list[dict[str, Any]],
    *,
    rounds: int,
    covered_tasks: int,
    next_round_covered_tasks: int = 0,
    levels: tuple[str, ...] = ("high",),
    observed: dict[str, tuple[str, ...]] | None = None,
) -> ScoredConfiguration:
    """Build a `ScoredConfiguration` from deterministic sample rows."""
    attempts: dict[str, int] = defaultdict(int)
    successes: dict[str, int] = defaultdict(int)
    included_rewards = []
    for sample in samples:
        attempts[sample["task_key"]] += 1
        if sample["solved"]:
            successes[sample["task_key"]] += 1
        if sample["included"]:
            included_rewards.append(sample["reward"])
    return ScoredConfiguration(
        rounds=rounds,
        covered_tasks=covered_tasks,
        next_round_covered_tasks=next_round_covered_tasks,
        mean_score=(
            sum(included_rewards) / len(included_rewards) if included_rewards else None
        ),
        attempts=dict(attempts),
        successes=dict(successes),
        judges=[],
        samples=samples,
        levels=levels,
        observed=observed or {},
    )


def _model_group(
    group_id: UUID = GROUP_ID_1,
    *,
    name: str = "Model A",
    v_from: int = 1,
    v_to: int = 2,
    harness_versions: dict[str, list[str]] | None = None,
    effort: str = "high",
) -> LeaderboardModelGroupDefinition:
    """One saved model group definition for tests."""
    return LeaderboardModelGroupDefinition(
        group_id=group_id,
        name=name,
        model_provider="openai",
        model_name="model-a",
        reasoning_effort=effort,
        task_version_from=v_from,
        task_version_to=v_to,
        harness_versions=harness_versions or {"codex": ["1.0.0", "2.0.0"]},
    )


class _RowsResult:
    """Iterable mock result object matching SQLAlchemy `Result` iteration."""

    def __init__(self, rows: list[Any]) -> None:
        """Store matched rows for `.all()` and iteration."""
        self._rows = rows

    def __iter__(self) -> Any:
        """Iterate over matched rows."""
        return iter(self._rows)

    def all(self) -> list[Any]:
        """Return all matched rows."""
        return list(self._rows)


@dataclass
class _CompiledCapture:
    """Mock session that compiles PostgreSQL SQL and returns matching 6-tuple rows."""

    rows: list[tuple[str, UUID, int | None, UUID, str, UUID]]
    sqls: list[str]
    params: list[dict[str, Any]]

    def __init__(
        self, rows: list[tuple[str, UUID, int | None, UUID, str, UUID]]
    ) -> None:
        """Store candidate ungraded failure rows and empty capture buffers."""
        self.rows = rows
        self.sqls = []
        self.params = []

    async def execute(self, statement: Any, *_args: Any, **_kwargs: Any) -> Any:
        """Compile *statement* for PostgreSQL and return rows matching its binds."""
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        params = dict(compiled.params)
        self.sqls.append(sql)
        self.params.append(params)
        return _RowsResult(self._filter_rows(sql, params))

    def _filter_rows(
        self, sql: str, params: dict[str, Any]
    ) -> list[tuple[str, UUID, int | None, UUID, str, UUID]]:
        """Mirror the SQL WHERE and Dataset pre-version_rank highest-version filter."""
        # Collect digest and pool binds from the outer WHERE.
        digests = {
            v
            for k, v in params.items()
            if k.startswith("config_digest") and isinstance(v, str)
        }
        for k, v in params.items():
            if k.startswith("config_digest") and isinstance(v, list):
                digests.update(v)
        pools: set[str] | None = None
        if "round_pool IN" in sql:
            pools = set()
            for k, v in params.items():
                if k.startswith("round_pool") and isinstance(v, str):
                    pools.add(v)
                elif k.startswith("round_pool") and isinstance(v, list):
                    pools.update(v)
        # Extract allowed (task_id, version) pairs if pre-filter CTE is present.
        admitted_pairs: set[tuple[UUID, int]] | None = None
        if "admitted_ungraded_trials" in sql:
            uuid_lists = [
                v
                for v in params.values()
                if isinstance(v, list) and v and isinstance(v[0], UUID)
            ]
            int_lists = [
                v
                for v in params.values()
                if isinstance(v, list) and v and isinstance(v[0], int)
            ]
            if uuid_lists and int_lists:
                # Pair arrays share identical length for unnest(tasks, versions).
                for u_list in uuid_lists:
                    for i_list in int_lists:
                        if len(u_list) == len(i_list):
                            admitted_pairs = set(zip(u_list, i_list, strict=True))
                            break
                    if admitted_pairs is not None:
                        break
        # Allowed task_ids from outer ANY(:tasks) array bind.
        task_filter: set[UUID] = set()
        for v in params.values():
            if isinstance(v, list) and v and isinstance(v[0], UUID):
                task_filter.update(v)
        candidates = [
            row
            for row in self.rows
            if (not digests or row[0] in digests)
            and (not task_filter or row[1] in task_filter)
            and (pools is None or row[4] in pools)
            and (admitted_pairs is None or (row[1], row[2]) in admitted_pairs)
        ]
        # Mirror Dataset version_rank == 1 per (digest, pool, task, ordinal).
        if "community" in sql:
            ordinals: dict[tuple[str, str, UUID, int | None], int] = defaultdict(int)
            by_slot: dict[tuple[str, str, UUID, int], list[tuple[Any, ...]]] = (
                defaultdict(list)
            )
            for row in candidates:
                key = (row[0], row[4], row[1], row[2])
                ordinals[key] += 1
                by_slot[(row[0], row[4], row[1], ordinals[key])].append(row)
            candidates = [
                max(group, key=lambda r: r[2] if r[2] is not None else -1)
                for group in by_slot.values()
            ]
        return sorted(candidates, key=lambda r: r[3])


@pytest.mark.asyncio
async def test_incomplete_rows_omitted_from_selection_and_failed_attempts() -> None:
    """Incomplete 0/3 and 2/3 rows emit no Analyze entries while page keeps progress."""
    two_samples = [
        _sample(T1, 1, reward=1.0, included=True),
        _sample(T2, 2, reward=0.0, included=True),
    ]
    scored_2 = _scored(
        two_samples, rounds=0, covered_tasks=2, next_round_covered_tasks=2
    )
    std_row = leaderboard_row(STD_DIGEST, scored_2, TASK_KEYS)
    assert all(e.included for e in std_row.evidence)
    model_rows = _model_rows(
        [_model_group()],
        TASK_KEYS,
        {str(GROUP_ID_1): scored_2},
        {str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())]},
        round_group=None,
    )
    assert all(e.included for e in model_rows[0].evidence)
    empty_model_rows = _model_rows(
        [_model_group()], TASK_KEYS, {}, {}, round_group=None
    )

    for rows, windows in (
        ([std_row], None),
        (model_rows, {GROUP_ID_1: (1, 2)}),
        (empty_model_rows, {GROUP_ID_1: (1, 2)}),
    ):
        chosen = _selection(rows, windows)
        assert chosen["meta"] == []
        assert chosen["complete"] == []
        assert chosen["trials"] == []
        assert chosen["configs"] == []
        assert chosen["digests"] == {}
        assert chosen["runs"] == []
        session = _CompiledCapture(
            [
                (
                    STD_DIGEST,
                    T1,
                    1,
                    UUID("30000000-0000-0000-0000-000000000001"),
                    str(POOL_R1),
                    JOB_R1,
                )
            ]
        )
        source = BoardSource(
            private_group_scope(BENCHMARK_ID, OWNER.user_id, OWNER),
            runs=True,
            counted=sa.true(),
        )
        assert await _failed_attempts(cast(Any, session), source, chosen) == []
        assert session.sqls == []

    # Mixed complete 3/3 + incomplete 2/3 passed together keeps only complete rows.
    complete_3 = _scored(
        [_sample(T1, 11), _sample(T2, 12), _sample(T3, 13)], rounds=1, covered_tasks=3
    )
    mixed_models = _model_rows(
        [_model_group(GROUP_ID_1, name="Full"), _model_group(GROUP_ID_2, name="Part")],
        TASK_KEYS,
        {str(GROUP_ID_1): complete_3, str(GROUP_ID_2): scored_2},
        {
            str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())],
            str(GROUP_ID_2): [(ALT_DIGEST, _cfg_doc(harness_version="2.0.0"))],
        },
        round_group=None,
    )
    mixed_chosen = _selection(mixed_models, {GROUP_ID_1: (1, 2), GROUP_ID_2: (1, 2)})
    assert [m["group_id"] for m in mixed_chosen["meta"]] == [str(GROUP_ID_1)]
    assert list(mixed_chosen["digests"]) == [STD_DIGEST]
    assert len(mixed_chosen["trials"]) == 3

    # Stored page keeps 2/3 progress through split_evidence and restore_evidence.
    page = BenchmarkLeaderboardPage(
        items=[],
        total=0,
        limit=50,
        offset=0,
        benchmark_id=BENCHMARK_ID,
        revision="rev-1",
        revisions=[],
        incomplete=[std_row],
        unresolved_group_ids=[],
    )
    page_dict = page.model_dump(mode="json")
    page_id = UUID("60000000-0000-0000-0000-000000000001")
    parts = split_evidence(page_dict, page_id)
    assert page_dict["incomplete"][0]["covered_tasks"] == 2
    assert page_dict["incomplete"][0]["unfinished"] is True
    assert page_dict["incomplete"][0]["evidence_count"] == 2
    restored_ok = await restore_evidence(
        SimpleNamespace(),  # type: ignore[arg-type]
        UUID("70000000-0000-0000-0000-000000000001"),
        page_dict,
        page_id,
        parts={p.part: {"digest": p.digest, "content": p.content} for p in parts},
    )
    assert restored_ok is True
    assert len(page_dict["incomplete"][0]["evidence"]) == 2


@pytest.mark.asyncio
async def test_complete_plus_partial_excludes_partial_provenance_and_failures() -> None:
    """Partial Round 2 digests, pools, and unsampled versions stay out of failures."""
    r1_r2_samples = [
        _sample(
            T1,
            1,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            task_version=1,
        ),
        _sample(
            T2,
            2,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            task_version=1,
        ),
        _sample(
            T3,
            3,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            task_version=1,
        ),
        _sample(
            T1,
            4,
            digest=ALT_DIGEST,
            pool=POOL_R2,
            sample_round=2,
            included=False,
            task_version=2,
            harness_version="2.0.0",
        ),
        _sample(
            T2,
            5,
            digest=ALT_DIGEST,
            pool=POOL_R2,
            sample_round=2,
            included=False,
            task_version=2,
            harness_version="2.0.0",
        ),
    ]
    scored = _scored(
        r1_r2_samples, rounds=1, covered_tasks=3, next_round_covered_tasks=2
    )
    rows = _model_rows(
        [_model_group(v_from=1, v_to=2)],
        TASK_KEYS,
        {str(GROUP_ID_1): scored},
        {
            str(GROUP_ID_1): [
                (STD_DIGEST, _cfg_doc(harness_version="1.0.0")),
                (ALT_DIGEST, _cfg_doc(harness_version="2.0.0")),
            ]
        },
        round_group=None,
    )
    chosen = _selection(rows, {GROUP_ID_1: (1, 2)})
    key = chosen["meta"][0]["key"]
    assert list(chosen["digests"]) == [STD_DIGEST]
    assert chosen["runs"] == [POOL_R1]
    assert chosen["row_runs"] == {key: {str(POOL_R1)}}
    assert chosen["versions"][key] == {(T1, 1), (T2, 1), (T3, 1)}

    f_r1_kept = UUID("30000000-0000-0000-0000-000000000001")
    f_r2_pool = UUID("30000000-0000-0000-0000-000000000002")
    f_r2_digest = UUID("30000000-0000-0000-0000-000000000003")
    f_r2_ver = UUID("30000000-0000-0000-0000-000000000004")
    session = _CompiledCapture(
        [
            (STD_DIGEST, T3, 1, f_r1_kept, str(POOL_R1), JOB_R1),
            (STD_DIGEST, T1, 1, f_r2_pool, str(POOL_R2), JOB_R2),
            (ALT_DIGEST, T1, 1, f_r2_digest, str(POOL_R1), JOB_R2),
            (STD_DIGEST, T1, 2, f_r2_ver, str(POOL_R1), JOB_R2),
        ]
    )
    source = BoardSource(
        private_group_scope(BENCHMARK_ID, OWNER.user_id, OWNER),
        runs=True,
        counted=sa.true(),
    )
    failed = await _failed_attempts(cast(Any, session), source, chosen)
    assert [trial for _, trial, _ in failed] == [str(f_r1_kept)]


@pytest.mark.asyncio
async def test_legacy_standard_versionless_admission_and_ordinal_distinction() -> None:
    """Legacy Standard keeps versionless admission; Saved Standard filters versions."""
    legacy_samples = [
        _sample(T1, 1, include_executed_version=False),
        _sample(T2, 2, include_executed_version=False),
        _sample(T3, 3, include_executed_version=False),
    ]
    legacy_row = leaderboard_row(
        STD_DIGEST,
        _scored(legacy_samples, rounds=1, covered_tasks=3),
        TASK_KEYS,
    )
    assert all(e.task_version is None for e in legacy_row.evidence)
    legacy_chosen = _selection([legacy_row], None)
    f_v1 = UUID("30000000-0000-0000-0000-000000000011")
    f_v2 = UUID("30000000-0000-0000-0000-000000000012")
    bench_source = BoardSource(
        private_group_scope(BENCHMARK_ID, OWNER.user_id, OWNER),
        runs=True,
        counted=sa.true(),
    )
    legacy_session = _CompiledCapture(
        [
            (STD_DIGEST, T1, 1, f_v1, str(POOL_R1), JOB_R1),
            (STD_DIGEST, T1, 2, f_v2, str(POOL_R1), JOB_R1),
        ]
    )
    legacy_failed = await _failed_attempts(
        cast(Any, legacy_session), bench_source, legacy_chosen
    )
    assert {trial for _, trial, _ in legacy_failed} == {str(f_v1), str(f_v2)}

    # Saved Standard with known v1 rejects unsampled v2 failure.
    saved_samples = [
        _sample(T1, 11, task_version=1),
        _sample(T2, 12, task_version=1),
        _sample(T3, 13, task_version=1),
    ]
    saved_row = leaderboard_row(
        STD_DIGEST, _scored(saved_samples, rounds=1, covered_tasks=3), TASK_KEYS
    )
    saved_chosen = _selection([saved_row], None)
    saved_session = _CompiledCapture(
        [
            (STD_DIGEST, T1, 1, f_v1, str(POOL_R1), JOB_R1),
            (STD_DIGEST, T1, 2, f_v2, str(POOL_R1), JOB_R1),
        ]
    )
    saved_failed = await _failed_attempts(
        cast(Any, saved_session), bench_source, saved_chosen
    )
    assert [trial for _, trial, _ in saved_failed] == [str(f_v1)]
    assert "admitted_ungraded_trials" not in saved_session.sqls[0]

    # Existing ordinal replacement (regrade or Dataset v2 representative at ordinal 1,
    # included=True) updates Analyze; partial next ordinal (included=False) does not.
    replaced_ord1 = [
        _sample(T1, 21, sample_round=1, included=True, task_version=2, reward=0.5),
        _sample(T2, 22, sample_round=1, included=True, task_version=1, reward=1.0),
        _sample(T3, 23, sample_round=1, included=True, task_version=1, reward=1.0),
        _sample(T1, 24, sample_round=2, included=False, task_version=3, reward=0.0),
    ]
    ord_row = leaderboard_row(
        STD_DIGEST,
        _scored(replaced_ord1, rounds=1, covered_tasks=3, next_round_covered_tasks=1),
        TASK_KEYS,
    )
    ord_chosen = _selection([ord_row], None)
    assert len(ord_chosen["trials"]) == 3
    assert str(replaced_ord1[0]["trial_id"]) in ord_chosen["trials"]
    assert str(replaced_ord1[3]["trial_id"]) not in ord_chosen["trials"]
    assert ord_chosen["versions"][ord_chosen["meta"][0]["key"]] == {
        (T1, 2),
        (T2, 1),
        (T3, 1),
    }


@pytest.mark.asyncio
async def test_shared_digest_per_row_runs_and_dataset_no_run_id_comparison() -> None:
    """R-PerRow isolates shared POOL_R2 on runs=True; runs=False skips run IDs."""
    # Two complete Model Benchmark groups sharing STD_DIGEST on POOL_R1 & POOL_R2.
    g1_samples = [
        _sample(
            T1,
            1,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            task_version=1,
        ),
        _sample(
            T2,
            2,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            task_version=1,
        ),
        _sample(
            T3,
            3,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            task_version=1,
        ),
        _sample(
            T1,
            4,
            digest=STD_DIGEST,
            pool=POOL_R2,
            sample_round=2,
            included=False,
            task_version=2,
        ),
    ]
    g2_samples = [
        _sample(
            T1,
            5,
            digest=STD_DIGEST,
            pool=POOL_R2,
            sample_round=1,
            included=True,
            task_version=2,
        ),
        _sample(
            T2,
            6,
            digest=STD_DIGEST,
            pool=POOL_R2,
            sample_round=1,
            included=True,
            task_version=2,
        ),
        _sample(
            T3,
            7,
            digest=STD_DIGEST,
            pool=POOL_R2,
            sample_round=1,
            included=True,
            task_version=2,
        ),
    ]
    g1 = _model_group(GROUP_ID_1, name="Full G1", v_from=1, v_to=2)
    g2 = _model_group(GROUP_ID_2, name="Full G2", v_from=2, v_to=2)
    rows = _model_rows(
        [g1, g2],
        TASK_KEYS,
        {
            str(GROUP_ID_1): _scored(
                g1_samples, rounds=1, covered_tasks=3, next_round_covered_tasks=1
            ),
            str(GROUP_ID_2): _scored(g2_samples, rounds=1, covered_tasks=3),
        },
        {
            str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())],
            str(GROUP_ID_2): [(STD_DIGEST, _cfg_doc())],
        },
        round_group=None,
    )
    chosen = _selection(rows, {GROUP_ID_1: (1, 2), GROUP_ID_2: (2, 2)})
    key_by_group = {m["group_id"]: m["key"] for m in chosen["meta"]}
    k1, k2 = key_by_group[str(GROUP_ID_1)], key_by_group[str(GROUP_ID_2)]

    # Sibling-sampled (T1, v2) error in G1's POOL_R1 counts (analyze-board.md).
    f_g1_sibling_ver = UUID("30000000-0000-0000-0000-000000000021")
    # Failure in POOL_R2 belongs only to G2, not G1 (included runs = {POOL_R1}).
    f_r2_only = UUID("30000000-0000-0000-0000-000000000022")
    bench_source = BoardSource(
        private_group_scope(BENCHMARK_ID, OWNER.user_id, OWNER),
        runs=True,
        counted=sa.true(),
    )
    session = _CompiledCapture(
        [
            (STD_DIGEST, T1, 2, f_g1_sibling_ver, str(POOL_R1), JOB_R1),
            (STD_DIGEST, T1, 2, f_r2_only, str(POOL_R2), JOB_R2),
        ]
    )
    failed = await _failed_attempts(cast(Any, session), bench_source, chosen)
    assert {(k, t) for k, t, _ in failed} == {
        (k1, str(f_g1_sibling_ver)),
        (k2, str(f_r2_only)),
    }
    # Dataset source (runs=False) emits no round_pool filter and admits 'community'.
    ds_rows = _model_rows(
        [g1],
        TASK_KEYS,
        {str(GROUP_ID_1): _scored(g1_samples[:3], rounds=1, covered_tasks=3)},
        {str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())]},
        round_group=DATASET_ID,
    )
    ds_chosen = _selection(ds_rows, {GROUP_ID_1: (1, 2)})
    ds_source = BoardSource(community_scope(DATASET_ID), runs=False, counted=sa.true())
    f_comm = UUID("30000000-0000-0000-0000-000000000023")
    ds_session = _CompiledCapture([(STD_DIGEST, T1, 1, f_comm, "community", JOB_R1)])
    ds_failed = await _failed_attempts(cast(Any, ds_session), ds_source, ds_chosen)
    assert len(ds_failed) == 1
    assert ds_failed[0][1] == str(f_comm)
    assert "round_pool IN" not in ds_session.sqls[0]


@pytest.mark.asyncio
async def test_dataset_pair_filter_before_version_rank_and_disjoint_windows() -> None:
    """Dataset pair pre-filter keeps v1 over partial v2 and preserves highest rep."""
    # Case 1: Only v1 sampled -> partial v2 filtered out before version_rank.
    v1_samples = [
        _sample(T1, 1, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T2, 2, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T3, 3, digest=STD_DIGEST, pool="community", task_version=1),
    ]
    std_ds_row = leaderboard_row(
        STD_DIGEST,
        _scored(v1_samples, rounds=1, covered_tasks=3),
        TASK_KEYS,
        round_group=DATASET_ID,
    )
    chosen_v1 = _selection([std_ds_row], None)
    f_v1 = UUID("30000000-0000-0000-0000-000000000031")
    f_v2 = UUID("30000000-0000-0000-0000-000000000032")
    ds_source = BoardSource(community_scope(DATASET_ID), runs=False, counted=sa.true())
    session_v1 = _CompiledCapture(
        [
            (STD_DIGEST, T1, 1, f_v1, "community", JOB_R1),
            (STD_DIGEST, T1, 2, f_v2, "community", JOB_R2),
        ]
    )
    failed_v1 = await _failed_attempts(cast(Any, session_v1), ds_source, chosen_v1)
    assert [t for _, t, _ in failed_v1] == [str(f_v1)]
    # Verify SQL compilation separately from mock row behavior:
    # admitted_ungraded_trials feeds represented_stored_trials with exact pair binds.
    sql = session_v1.sqls[0]
    params = session_v1.params[0]
    assert "admitted_ungraded_trials" in sql
    assert "represented_stored_trials" in sql
    assert sql.index("admitted_ungraded_trials") < sql.index(
        "represented_stored_trials"
    )
    assert "(numbered_stored_trials.task_id, tasks.version) IN" in sql
    assert "config_digest, numbered_stored_trials.task_id" not in sql
    pair_uuids = [
        v
        for v in params.values()
        if isinstance(v, list) and len(v) == 3 and all(isinstance(x, UUID) for x in v)
    ]
    pair_ints = [
        v
        for v in params.values()
        if isinstance(v, list) and len(v) == 3 and all(isinstance(x, int) for x in v)
    ]
    assert any(
        set(zip(u, i, strict=True)) == {(T1, 1), (T2, 1), (T3, 1)}
        for u in pair_uuids
        for i in pair_ints
    )

    # Case 2: Disjoint windows sharing STD_DIGEST keep one highest rep (v2).
    g1 = _model_group(GROUP_ID_1, name="V1 Only", v_from=1, v_to=1)
    g2 = _model_group(GROUP_ID_2, name="V2 Only", v_from=2, v_to=2)
    v2_samples = [
        _sample(T1, 4, digest=STD_DIGEST, pool="community", task_version=2),
        _sample(T2, 5, digest=STD_DIGEST, pool="community", task_version=2),
        _sample(T3, 6, digest=STD_DIGEST, pool="community", task_version=2),
    ]
    disjoint_rows = _model_rows(
        [g1, g2],
        TASK_KEYS,
        {
            str(GROUP_ID_1): _scored(v1_samples, rounds=1, covered_tasks=3),
            str(GROUP_ID_2): _scored(v2_samples, rounds=1, covered_tasks=3),
        },
        {
            str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())],
            str(GROUP_ID_2): [(STD_DIGEST, _cfg_doc())],
        },
        round_group=DATASET_ID,
    )
    chosen_disjoint = _selection(
        disjoint_rows, {GROUP_ID_1: (1, 1), GROUP_ID_2: (2, 2)}
    )
    key_by_group = {m["group_id"]: m["key"] for m in chosen_disjoint["meta"]}
    creator_src = BoardSource(
        creator_scope(DATASET_ID, OWNER.user_id), runs=False, counted=sa.true()
    )
    session_both = _CompiledCapture(
        [
            (STD_DIGEST, T1, 1, f_v1, "community", JOB_R1),
            (STD_DIGEST, T1, 2, f_v2, "community", JOB_R2),
        ]
    )
    failed_both = await _failed_attempts(
        cast(Any, session_both), creator_src, chosen_disjoint
    )
    # Highest-version representative (f_v2) wins ordinal 1 and matches G2 only.
    assert [(k, t) for k, t, _ in failed_both] == [
        (key_by_group[str(GROUP_ID_2)], str(f_v2))
    ]


def test_analyze_meta_labels_isolated_without_parsing_mixed() -> None:
    """Analyze meta derives labels from included originals without parsing Mixed."""
    # Case A: Round 1 D1 (codex 1.0.0, high) + partial Round 2 D2 (claude 2.0.0).
    samples = [
        _sample(
            T1,
            1,
            digest=STD_DIGEST,
            sample_round=1,
            included=True,
            harness="codex",
            harness_version="1.0.0",
            effort=PROVIDER_DEFAULT,
        ),
        _sample(
            T2,
            2,
            digest=STD_DIGEST,
            sample_round=1,
            included=True,
            harness="codex",
            harness_version="1.0.0",
            effort=PROVIDER_DEFAULT,
        ),
        _sample(
            T3,
            3,
            digest=STD_DIGEST,
            sample_round=1,
            included=True,
            harness="codex",
            harness_version="1.0.0",
            effort=PROVIDER_DEFAULT,
        ),
        _sample(
            T1,
            4,
            digest=ALT_DIGEST,
            sample_round=2,
            included=False,
            harness="claude-code",
            harness_version="2.0.0",
            effort=PROVIDER_DEFAULT,
        ),
    ]
    scored = _scored(
        samples,
        rounds=1,
        covered_tasks=3,
        next_round_covered_tasks=1,
        levels=("high", "medium"),
        observed={STD_DIGEST: ("high",), ALT_DIGEST: ("medium",)},
    )
    row = leaderboard_row(STD_DIGEST, scored, TASK_KEYS)
    merge_original_configurations(
        row,
        [
            (
                STD_DIGEST,
                _cfg_doc(
                    harness="codex", harness_version="1.0.0", effort=PROVIDER_DEFAULT
                ),
            ),
            (
                ALT_DIGEST,
                _cfg_doc(
                    harness="claude-code",
                    harness_version="2.0.0",
                    effort=PROVIDER_DEFAULT,
                ),
            ),
        ],
        scored.observed,
    )
    # Leaderboard page keeps Mixed labels across all samples.
    assert row.configuration.harness == "Mixed (claude-code, codex)"
    assert row.configuration.harness_version == "Mixed (1.0.0, 2.0.0)"
    assert row.configuration.effective_reasoning_effort == "Mixed (high, medium)"
    # Analyze meta uses included D1 only.
    chosen = _selection([row], None)
    meta = chosen["meta"][0]
    assert meta["harness"] == "codex"
    assert meta["harness_version"] == "1.0.0"
    assert meta["effort_label"] == "high"

    # Case B: Two included digests (high, low) + excluded 3rd (medium): Analyze stays
    # Mixed (high, low) on Standard and Model; page keeps all three without PrivateAttr.
    three_samples = [
        _sample(
            T1,
            11,
            digest=STD_DIGEST,
            sample_round=1,
            included=True,
            harness="codex",
            harness_version="1.0.0",
            effort=PROVIDER_DEFAULT,
        ),
        _sample(
            T2,
            12,
            digest=ALT_DIGEST,
            sample_round=1,
            included=True,
            harness="codex",
            harness_version="2.0.0",
            effort=PROVIDER_DEFAULT,
        ),
        _sample(
            T3,
            13,
            digest=ALT_DIGEST,
            sample_round=1,
            included=True,
            harness="codex",
            harness_version="2.0.0",
            effort=PROVIDER_DEFAULT,
        ),
        _sample(
            T1,
            14,
            digest=THIRD_DIGEST,
            sample_round=2,
            included=False,
            harness="claude-code",
            harness_version="3.0.0",
            effort=PROVIDER_DEFAULT,
        ),
    ]
    three_scored = _scored(
        three_samples,
        rounds=1,
        covered_tasks=3,
        next_round_covered_tasks=1,
        levels=("high", "low", "medium"),
        observed={
            STD_DIGEST: ("high",),
            ALT_DIGEST: ("low",),
            THIRD_DIGEST: ("medium",),
        },
    )
    three_docs = [
        (
            STD_DIGEST,
            _cfg_doc(harness="codex", harness_version="1.0.0", effort=PROVIDER_DEFAULT),
        ),
        (
            ALT_DIGEST,
            _cfg_doc(harness="codex", harness_version="2.0.0", effort=PROVIDER_DEFAULT),
        ),
        (
            THIRD_DIGEST,
            _cfg_doc(
                harness="claude-code", harness_version="3.0.0", effort=PROVIDER_DEFAULT
            ),
        ),
    ]
    std_three = leaderboard_row(STD_DIGEST, three_scored, TASK_KEYS)
    merge_original_configurations(std_three, three_docs, three_scored.observed)
    assert (
        std_three.configuration.effective_reasoning_effort
        == "Mixed (high, low, medium)"
    )
    dumped_std = std_three.model_dump(mode="json")
    assert "_included_effort_label" not in dumped_std
    assert "included_effort_label" not in dumped_std
    std_meta = _selection([std_three], None)["meta"][0]
    assert std_meta["harness"] == "codex"
    assert std_meta["harness_version"] == "Mixed (1.0.0, 2.0.0)"
    assert std_meta["effort_label"] == "Mixed (high, low)"

    model_three = _model_rows(
        [
            _model_group(
                GROUP_ID_1,
                effort=PROVIDER_DEFAULT,
                harness_versions={
                    "codex": ["1.0.0", "2.0.0"],
                    "claude-code": ["3.0.0"],
                },
            )
        ],
        TASK_KEYS,
        {str(GROUP_ID_1): three_scored},
        {str(GROUP_ID_1): three_docs},
        round_group=None,
    )[0]
    assert (
        model_three.configuration.effective_reasoning_effort
        == "Mixed (high, low, medium)"
    )
    dumped_model = model_three.model_dump(mode="json")
    assert "_included_effort_label" not in dumped_model
    assert "included_effort_label" not in dumped_model
    model_meta = _selection([model_three], {GROUP_ID_1: (1, 2)})["meta"][0]
    assert model_meta["harness"] == "codex"
    assert model_meta["harness_version"] == "Mixed (1.0.0, 2.0.0)"
    assert model_meta["effort_label"] == "Mixed (high, low)"

    # Control: mixed default (empty observed) + Mixed (high, low) included digests
    # never treat DEFAULT_EFFORT_LABEL as a logged level or nest Mixed strings.
    default_plus_mixed = _scored(
        three_samples[:3],
        rounds=1,
        covered_tasks=3,
        levels=("high", "low"),
        observed={STD_DIGEST: (), ALT_DIGEST: ("high", "low")},
    )
    dm_row = leaderboard_row(STD_DIGEST, default_plus_mixed, TASK_KEYS)
    merge_original_configurations(dm_row, three_docs[:2], default_plus_mixed.observed)
    assert (
        dm_row.original_configurations[0]["effective_reasoning_effort"]
        == DEFAULT_EFFORT_LABEL
    )
    assert (
        dm_row.original_configurations[1]["effective_reasoning_effort"]
        == "Mixed (high, low)"
    )
    dm_meta = _selection([dm_row], None)["meta"][0]
    assert dm_meta["effort_label"] == "Mixed (high, low)"
    assert DEFAULT_EFFORT_LABEL not in dm_meta["effort_label"]

    # Empty observed levels on included digests yield DEFAULT_EFFORT_LABEL (not Mixed).
    empty_scored = _scored(
        three_samples,
        rounds=1,
        covered_tasks=3,
        next_round_covered_tasks=1,
        levels=("medium",),
        observed={STD_DIGEST: (), ALT_DIGEST: (), THIRD_DIGEST: ("medium",)},
    )
    empty_row = leaderboard_row(STD_DIGEST, empty_scored, TASK_KEYS)
    merge_original_configurations(empty_row, three_docs, empty_scored.observed)
    assert empty_row.configuration.effective_reasoning_effort == "medium"
    assert (
        _selection([empty_row], None)["meta"][0]["effort_label"] == DEFAULT_EFFORT_LABEL
    )

    # Explicit non-default reasoning_effort stays exact regardless of observed levels.
    explicit_row = leaderboard_row(
        STD_DIGEST,
        _scored(
            [
                _sample(T1, 21, effort="high"),
                _sample(T2, 22, effort="high"),
                _sample(T3, 23, effort="high"),
            ],
            rounds=1,
            covered_tasks=3,
            observed={STD_DIGEST: ("low",)},
        ),
        TASK_KEYS,
    )
    merge_original_configurations(
        explicit_row, [(STD_DIGEST, _cfg_doc(effort="high"))], {STD_DIGEST: ("low",)}
    )
    assert _selection([explicit_row], None)["meta"][0]["effort_label"] == "high"


@pytest.mark.asyncio
async def test_second_complete_round_admits_round_two_and_same_pool_boundary() -> None:
    """Round 2 admits Round-2 data; real _failed_attempts feeds board_inputs."""
    samples = [
        _sample(
            T1,
            1,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            harness_version="1.0.0",
        ),
        _sample(
            T2,
            2,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            harness_version="1.0.0",
        ),
        _sample(
            T3,
            3,
            digest=STD_DIGEST,
            pool=POOL_R1,
            sample_round=1,
            included=True,
            harness_version="1.0.0",
        ),
        _sample(
            T1,
            4,
            digest=ALT_DIGEST,
            pool=POOL_R2,
            sample_round=2,
            included=True,
            harness_version="2.0.0",
        ),
        _sample(
            T2,
            5,
            digest=ALT_DIGEST,
            pool=POOL_R2,
            sample_round=2,
            included=True,
            harness_version="2.0.0",
        ),
        _sample(
            T3,
            6,
            digest=ALT_DIGEST,
            pool=POOL_R2,
            sample_round=2,
            included=True,
            harness_version="2.0.0",
        ),
    ]
    scored = _scored(samples, rounds=2, covered_tasks=3)
    row = leaderboard_row(STD_DIGEST, scored, TASK_KEYS)
    merge_original_configurations(
        row,
        [
            (STD_DIGEST, _cfg_doc(harness_version="1.0.0")),
            (ALT_DIGEST, _cfg_doc(harness_version="2.0.0")),
        ],
        scored.observed,
    )
    chosen = _selection([row], None)
    assert len(chosen["trials"]) == 6
    assert set(chosen["digests"]) == {STD_DIGEST, ALT_DIGEST}
    assert chosen["runs"] == [POOL_R1, POOL_R2]
    assert chosen["meta"][0]["harness_version"] == "Mixed (1.0.0, 2.0.0)"

    # Feed same-pool unpositioned failure AND excluded-run control through real
    # `_failed_attempts` into `board_inputs`.
    same_pool_fail = UUID("30000000-0000-0000-0000-000000000099")
    excluded_pool = UUID("10000000-0000-0000-0000-000000000099")
    excluded_fail = UUID("30000000-0000-0000-0000-000000000098")
    source = BoardSource(
        private_group_scope(BENCHMARK_ID, OWNER.user_id, OWNER),
        runs=True,
        counted=sa.true(),
    )
    session = _CompiledCapture(
        [
            (STD_DIGEST, T1, 1, same_pool_fail, str(POOL_R1), JOB_R1),
            (STD_DIGEST, T1, 1, excluded_fail, str(excluded_pool), JOB_R2),
        ]
    )
    samples_n = len(chosen["trials"])
    for key, trial, pool in await _failed_attempts(cast(Any, session), source, chosen):
        chosen["configs"].append(key)
        chosen["trials"].append(trial)
        chosen["trial_runs"].append(pool)
    inputs = board_inputs(chosen, samples_n, True)
    assert any(m[1] == str(same_pool_fail) and m[4] is True for m in inputs.members)
    assert all(m[1] != str(excluded_fail) for m in inputs.members)


@pytest.mark.asyncio
async def test_public_positional_alignment_and_stored_measures_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public analysis/measures/by_task keep positional None holes for partials."""
    complete_row = _model_rows(
        [_model_group(GROUP_ID_1, name="Complete")],
        TASK_KEYS,
        {
            str(GROUP_ID_1): _scored(
                [_sample(T1, 1), _sample(T2, 2), _sample(T3, 3)],
                rounds=1,
                covered_tasks=3,
            )
        },
        {str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())]},
        round_group=None,
    )[0]
    partial_row = _model_rows(
        [_model_group(GROUP_ID_2, name="Partial")],
        TASK_KEYS,
        {
            str(GROUP_ID_2): _scored(
                [_sample(T1, 4), _sample(T2, 5)],
                rounds=0,
                covered_tasks=2,
                next_round_covered_tasks=2,
            )
        },
        {str(GROUP_ID_2): [(STD_DIGEST, _cfg_doc())]},
        round_group=None,
    )[0]
    items = [complete_row, partial_row]
    chosen = _selection([complete_row], {GROUP_ID_1: (1, 2), GROUP_ID_2: (1, 2)})
    keys = _item_keys(chosen, items)
    assert keys == [chosen["meta"][0]["key"], None]

    # Public parts keep length == 2 with None/null statistics at position 1.
    monkeypatch.setattr(
        public_benchmarks,
        "_public_row",
        lambda item: SimpleNamespace(
            model="m", harness="h", reasoning="r", unfinished=item.unfinished
        ),
    )
    key = keys[0]
    assert key is not None
    sectors = {
        "axes": [
            {
                "axis": TaxonomyAxis.DOMAIN,
                "unlabelled": 0,
                "terms": [
                    {"key": "d", "tasks": 6, "thin": False, "task_keys": ["o/t"]}
                ],
                "cells": [
                    {
                        "key": "reward",
                        "term": "d",
                        "config": key,
                        "mean": 0.75,
                        "n_tasks": 3,
                    }
                ],
            }
        ],
        "cross": [],
    }
    analysis = public_benchmarks._analysis(sectors, keys, items)
    assert analysis is not None
    assert len(analysis.models) == 2
    assert analysis.domains[0].means[0] is not None
    assert analysis.domains[0].means[1] is None

    measures = public_benchmarks._measures(
        [{"config": key, "key": "reward", "value": 0.75, "median": 0.75, "n": 3}],
        [{"config": key, "key": "cost_usd", "total": 1.25, "tasks": 3}],
        keys,
        ["g1", "g2"],
        items,
    )
    assert len(measures.rows) == 2
    assert measures.rows[0].measures[0].value == 0.75
    assert all(m.value is None and m.tasks == 0 for m in measures.rows[1].measures)
    assert measures.rows[1].rounds == []
    assert measures.rows[1].scored == 2

    member = SimpleNamespace(task=SimpleNamespace(org="o", name="t"))
    by_task = public_benchmarks._by_task(
        [{"key": "reward", "task": "o/t", "config": key, "mean": 0.75, "n": 1}],
        keys,
        ["g1", "g2"],
        [cast(Any, member)],
    )
    assert by_task["bytask:reward:0"].tasks[0].means == [0.75, None]

    # _stored_measures matches only complete rows (ignores absent incomplete row).
    board_id = UUID("80000000-0000-0000-0000-000000000001")
    scalar_values = iter([board_id, False])
    fake_session = SimpleNamespace(scalar=lambda _stmt: _async_val(next(scalar_values)))
    stored_doc = {
        "configurations": [
            {
                "key": "c_stored",
                "id": complete_row.configuration_id,
                "group_id": str(GROUP_ID_1),
                "trial_ids": list(chosen["trials"]),
            }
        ],
        "configs": [{"config": "c_stored", "key": "reward", "value": 0.75}],
        "cells": [{"config": "c_stored", "key": "reward", "task": "o/t", "mean": 0.75}],
    }
    monkeypatch.setattr(
        analyze_stats,
        "read_documents",
        lambda *_a, **_kw: _async_val({board_id: stored_doc}),
    )
    reused = await _stored_measures(
        cast(Any, fake_session), SETTINGS_ID, chosen, {"reward"}
    )
    assert reused is not None
    assert reused[0][0]["config"] == key

    # All-incomplete page_selection returns zero trials and zero configs.
    monkeypatch.setattr(
        analyze_stats,
        "_group_windows",
        lambda *_a, **_kw: _async_val({GROUP_ID_2: (1, 2)}),
    )
    benchmark = SimpleNamespace(benchmark_id=BENCHMARK_ID, owner_id=OWNER.user_id)
    stranger_chosen = await page_selection(
        cast(Any, _CompiledCapture([])),
        cast(Any, benchmark),
        SETTINGS_ID,
        STRANGER,
        [partial_row],
    )
    assert stranger_chosen["trials"] == []
    assert stranger_chosen["meta"] == []


async def _async_val(value: Any) -> Any:
    """Awaitable wrapper returning *value* for lightweight async stubs."""
    return value


@pytest.mark.asyncio
async def test_document_full_rounds_marker_held_updates_parts_and_backfill_predicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify full_rounds marker, SCORED hold, split, backfill, and _SHAPE_DIGEST."""
    assert "full_rounds" in BOARD_SECTIONS
    # _document holds cleanly under SCORED on an empty complete set.
    board_id = UUID("90000000-0000-0000-0000-000000000001")
    source = BoardSource(
        private_group_scope(BENCHMARK_ID, OWNER.user_id, OWNER),
        runs=True,
        counted=sa.true(),
    )
    monkeypatch.setattr(
        analyze_stats, "built_boards", lambda *_a, **_kw: _async_val({board_id})
    )
    monkeypatch.setattr(
        analyze_stats, "run_going_on", lambda *_a, **_kw: _async_val(True)
    )
    held: set[UUID] = set()
    tok_scored = analyze_parts.SCORED.set({board_id: [("org", "task", (STD_DIGEST,))]})
    tok_held = analyze_parts.HELD.set(held)
    try:
        trials, runs, doc, _inputs = await _document(
            cast(Any, _CompiledCapture([])),
            source,
            [],
            {"id": "g", "name": "G", "partition_id": "", "revision": None},
            board=board_id,
        )
        assert trials == []
        assert runs == []
        assert doc is None
        assert board_id in held
    finally:
        analyze_parts.SCORED.reset(tok_scored)
        analyze_parts.HELD.reset(tok_held)

    # Full build emits full_rounds == True and split/assemble keeps it in BOARD_PART.
    monkeypatch.setattr(
        analyze_stats, "read_cells", lambda *_a, **_kw: _async_val(None)
    )

    class _EmptyDocSession:
        """Minimal session answering _document SQL reads with empty rows."""

        async def execute(self, *_a: Any, **_kw: Any) -> Any:
            """Return empty result set for descriptive/stats/sector SQL."""
            return _RowsResult([])

    _, _, built_doc, _ = await _document(
        cast(Any, _EmptyDocSession()),
        source,
        [],
        {"id": "g", "name": "G", "partition_id": "", "revision": None},
    )
    assert built_doc is not None
    assert built_doc["full_rounds"] is True
    parts = analyze_parts.split(built_doc)
    board_part = next(p for p in parts if p.part == analyze_parts.BOARD_PART)
    assert board_part.content["full_rounds"] is True
    assert (
        analyze_parts.assemble([(p.part, p.content) for p in parts])["full_rounds"]
        is True
    )

    # backfill_board_sections compiles predicates for group, dataset, and setups.
    captured_sql: list[tuple[str, dict[str, Any]]] = []

    class _BackfillSession:
        """Session capturing compiled backfill SQL across group, dataset, setups."""

        async def scalars(self, stmt: Any) -> list[Any]:
            """Record group/dataset backfill query."""
            c = stmt.compile(dialect=postgresql.dialect())
            captured_sql.append((str(c), dict(c.params)))
            return []

        async def execute(self, stmt: Any) -> Any:
            """Record model setup backfill queries."""
            c = stmt.compile(dialect=postgresql.dialect())
            captured_sql.append((str(c), dict(c.params)))
            return SimpleNamespace(all=lambda: [])

    @asynccontextmanager
    async def _begin() -> Any:
        """No-op transaction context for mocked backfill session."""
        yield

    @asynccontextmanager
    async def _sessions() -> Any:
        """Yield mocked backfill session with a no-op transaction block."""
        s = _BackfillSession()
        s.begin = _begin  # type: ignore[attr-defined]
        yield s

    assert await backfill_board_sections(_sessions) == 0  # type: ignore[arg-type]
    assert len(captured_sql) == 3  # group+dataset union, benchmark setup, dataset setup
    group_ds_sql, group_ds_params = captured_sql[0]
    assert "analyze_group_stats" in group_ds_sql
    assert "analyze_dataset_stats" in group_ds_sql
    assert "analyze_board_configs" in group_ds_sql
    assert "task_keys" in str(group_ds_params.values())
    assert "saved_order" in str(group_ds_params.values())
    assert "full_rounds" in str(group_ds_params.values())
    assert "retried" in str(group_ds_params.values())
    assert "complete" in str(group_ds_params.values())
    assert "analyze_model_stats" in captured_sql[1][0]
    assert "analyze_dataset_model_stats" in captured_sql[2][0]

    # Public shape digest incorporates full_rounds rule marker.
    without_marker = public_benchmarks._digest(
        [
            public_benchmarks._bare(model.model_json_schema(mode="serialization"))
            for model in (
                public_benchmarks.PublicLeaderboard,
                public_benchmarks.PublicAnalysis,
                public_benchmarks.PublicMeasures,
                public_benchmarks.PublicByTask,
            )
        ]
        + [
            [
                public_benchmarks._FINE,
                public_benchmarks._DIGITS,
                public_benchmarks._NOISE,
            ],
            [public_benchmarks.BYTASK, public_benchmarks.CHUNK],
            list(public_benchmarks.MEASURED),
        ]
    )
    assert without_marker != public_benchmarks._SHAPE_DIGEST


@pytest.mark.asyncio
async def test_keep_page_preserves_partial_progress_and_next_round_score_after_split(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_keep_page splits evidence and keeps next_round_score and partial progress."""
    samples = [
        _sample(T1, 1, sample_round=1, reward=0.0, included=True),
        _sample(T2, 2, sample_round=1, reward=1.0, included=True),
        _sample(T3, 3, sample_round=1, reward=1.0, included=True),
        _sample(T1, 4, sample_round=2, reward=0.5, included=False),
        _sample(T2, 5, sample_round=2, reward=1.0, included=False),
    ]
    row = leaderboard_row(
        STD_DIGEST,
        _scored(samples, rounds=1, covered_tasks=3, next_round_covered_tasks=2),
        TASK_KEYS,
    )
    page = BenchmarkLeaderboardPage(
        items=[row],
        total=1,
        limit=50,
        offset=0,
        benchmark_id=BENCHMARK_ID,
        revision="rev-1",
        revisions=[],
        incomplete=[],
        unresolved_group_ids=[],
    ).with_scored([row], TASK_KEYS)
    stored_parts: list[Any] = []

    async def _record_parts(_s: Any, _b: Any, parts: Any) -> None:
        """Capture split evidence parts without a DB write."""
        stored_parts.extend(parts)

    monkeypatch.setattr(analyze_stats, "store_evidence", _record_parts)
    monkeypatch.setattr(
        analyze_stats, "scores_state", lambda *_a: _async_val((False, False))
    )
    monkeypatch.setattr(analyze_stats, "marks_of", lambda *_a: _async_val({}))
    board_row = AnalyzeGroupStats(
        benchmark_id=BENCHMARK_ID,
        group_id=GROUP_ID_1,
        partition_id="",
        board_id=UUID("99000000-0000-0000-0000-000000000001"),
    )
    await _keep_page(
        SimpleNamespace(),  # type: ignore[arg-type]
        board_row,
        page,
        (BENCHMARK_ID, GROUP_ID_1, ""),
        [e.trial_id for e in row.evidence],
        [POOL_R1],
        [POOL_R1],
        [T1, T2, T3],
    )
    assert board_row.page is not None
    assert board_row.page["items"][0]["next_round_covered_tasks"] == 2
    assert board_row.page["items"][0]["next_round_score"] == 0.75
    assert len(stored_parts) == 1
    ok = await restore_evidence(
        SimpleNamespace(),  # type: ignore[arg-type]
        board_row.board_id,
        board_row.page,
        board_row.page_id,
        parts={
            p.part: {"digest": p.digest, "content": p.content} for p in stored_parts
        },
    )
    assert ok is True
    assert len(board_row.page["items"][0]["evidence"]) == 5
