"""Full-round eligibility, Dataset ungraded pre-filtering, label isolation, public
positional alignment, and I2 backfill markers for Analyze boards (STA-867)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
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
    _add_attempts,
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


@dataclass(frozen=True)
class _UngradedRow:
    """One stored ungraded trial row in sample order, separating executed and family
    task versions and carrying `outcome_class` (`failed`, `void`, `unscored`)."""

    digest: str
    slot_task: UUID
    family_version: int | None
    executed_version: int | None
    outcome_class: str
    trial_id: UUID
    pool: str
    job_id: UUID


@dataclass
class _CompiledCapture:
    """Mock session that compiles PostgreSQL SQL and mirrors numbered -> admitted ->
    represented -> failed/void execution."""

    rows: list[_UngradedRow]
    sqls: list[str]
    params: list[dict[str, Any]]

    def __init__(
        self,
        rows: Sequence[_UngradedRow | tuple[str, UUID, int | None, UUID, str, UUID]],
    ) -> None:
        """Store candidate ungraded rows in sample order and empty capture buffers."""
        self.rows = [
            row
            if isinstance(row, _UngradedRow)
            else _UngradedRow(
                digest=row[0],
                slot_task=row[1],
                family_version=row[2],
                executed_version=row[2],
                outcome_class="failed",
                trial_id=row[3],
                pool=row[4],
                job_id=row[5],
            )
            for row in rows
        ]
        self.sqls = []
        self.params = []

    async def execute(self, statement: Any, *_args: Any, **_kwargs: Any) -> Any:
        """Compile *statement* for PostgreSQL and return rows matching its binds."""
        compiled = statement.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        params = dict(compiled.params)
        self.sqls.append(sql)
        self.params.append(params)
        if "replacing_job" in sql:  # No counted run replaced one on a retry.
            return _RowsResult([])
        return _RowsResult(self._filter_rows(sql, params))

    def _param_values(
        self, fragment: str, prefix: str, params: dict[str, Any]
    ) -> set[Any]:
        """Collect bound scalar or list values for *prefix* in *fragment*."""
        out: set[Any] = set()
        esc = re.escape(prefix)
        pattern = rf"(?:%\(({esc}[^)]*)\)s|__\[POSTCOMPILE_({esc}[^\]]*)\])"
        for m in re.finditer(pattern, fragment):
            name = m.group(1) or m.group(2)
            val = params.get(name)
            if isinstance(val, list):
                out.update(val)
            elif val is not None:
                out.add(val)
        return out

    def _filter_rows(
        self, sql: str, params: dict[str, Any]
    ) -> list[tuple[str, UUID, int | None, UUID, str, UUID]]:
        """Mirror numbered -> admitted -> represented -> outer failed/void."""
        dataset_scope = "community" in sql
        # 1. Number ordinals over every ungraded row (incl. unscored) before admission.
        ordinals: dict[tuple[str, str, UUID, int | None], int] = defaultdict(int)
        numbered: list[tuple[_UngradedRow, int]] = []
        for row in self.rows:
            ver_part = row.family_version if dataset_scope else 0
            key = (row.digest, row.pool, row.slot_task, ver_part)
            ordinals[key] += 1
            numbered.append((row, ordinals[key]))

        # 2. Apply Dataset admitted_ungraded_trials pre-filter parsed from compiled SQL.
        if "admitted_ungraded_trials" in sql:
            start = sql.index("admitted_ungraded_trials AS")
            end = sql.index("represented_stored_trials", start)
            admitted_sql = sql[start:end]
            triples_m = re.search(
                r"\(numbered_stored_trials\.config_digest,\s*"
                r"numbered_stored_trials\.task_id,\s*"
                r"(tasks\.version|numbered_stored_trials\.task_version)\)\s+IN\s+"
                r"\(SELECT\s+unnest\(%\((\w+)\)s[^,]+,\s*"
                r"unnest\(%\((\w+)\)s[^,]+,\s*"
                r"unnest\(%\((\w+)\)s",
                admitted_sql,
            )
            vless_joint_m = re.search(
                r"\(numbered_stored_trials\.config_digest,\s*"
                r"numbered_stored_trials\.task_id\)\s+IN\s+"
                r"\(SELECT\s+unnest\(%\((\w+)\)s[^,]+,\s*"
                r"unnest\(%\((\w+)\)s",
                admitted_sql,
            )
            legacy_pairs_m = re.search(
                r"\(numbered_stored_trials\.task_id,\s*"
                r"(tasks\.version|numbered_stored_trials\.task_version)\)\s+IN\s+"
                r"\(SELECT\s+unnest\(%\((\w+)\)s[^,]+,\s*"
                r"unnest\(%\((\w+)\)s",
                admitted_sql,
            )
            legacy_vless_m = re.search(
                r"numbered_stored_trials\.task_id\s*=\s*ANY\s*\(%\((\w+)\)s",
                admitted_sql,
            )
            if triples_m or vless_joint_m:
                admitted_triples: set[tuple[str, UUID, int]] = set()
                ver_col = "tasks.version"
                if triples_m:
                    ver_col = triples_m.group(1)
                    admitted_triples = set(
                        zip(
                            params[triples_m.group(2)],
                            params[triples_m.group(3)],
                            params[triples_m.group(4)],
                            strict=True,
                        )
                    )
                admitted_vless: set[tuple[str, UUID]] = set()
                if vless_joint_m:
                    admitted_vless = set(
                        zip(
                            params[vless_joint_m.group(1)],
                            params[vless_joint_m.group(2)],
                            strict=True,
                        )
                    )

                def _keep_joint(r: _UngradedRow) -> bool:
                    ver = (
                        r.executed_version
                        if ver_col == "tasks.version"
                        else r.family_version
                    )
                    return (
                        ver is not None
                        and (r.digest, r.slot_task, ver) in admitted_triples
                    ) or (r.digest, r.slot_task) in admitted_vless

                numbered = [(r, o) for r, o in numbered if _keep_joint(r)]
            else:
                legacy_digests = self._param_values(
                    admitted_sql, "config_digest", params
                )
                legacy_pairs: set[tuple[UUID, int]] = set()
                legacy_ver_col = "tasks.version"
                if legacy_pairs_m:
                    legacy_ver_col = legacy_pairs_m.group(1)
                    legacy_pairs = set(
                        zip(
                            params[legacy_pairs_m.group(2)],
                            params[legacy_pairs_m.group(3)],
                            strict=True,
                        )
                    )
                legacy_vless: set[UUID] = (
                    set(params[legacy_vless_m.group(1)]) if legacy_vless_m else set()
                )

                def _keep_legacy(r: _UngradedRow) -> bool:
                    ver = (
                        r.executed_version
                        if legacy_ver_col == "tasks.version"
                        else r.family_version
                    )
                    return r.digest in legacy_digests and (
                        (ver is not None and (r.slot_task, ver) in legacy_pairs)
                        or r.slot_task in legacy_vless
                    )

                numbered = [(r, o) for r, o in numbered if _keep_legacy(r)]

        # 3. Rank admitted rows by family_version per (digest, pool, task, ordinal).
        if dataset_scope:
            by_slot: dict[tuple[str, str, UUID, int], list[_UngradedRow]] = defaultdict(
                list
            )
            for row, ordinal in numbered:
                by_slot[(row.digest, row.pool, row.slot_task, ordinal)].append(row)
            candidates = [
                max(
                    group,
                    key=lambda r: (
                        r.family_version if r.family_version is not None else -1
                    ),
                )
                for group in by_slot.values()
            ]
        else:
            candidates = [row for row, _ in numbered]

        # 4. Apply outer WHERE: failed/void, digests, tasks, and pools.
        outer_sql = sql[sql.rfind("WHERE") :] if "WHERE" in sql else sql
        outer_digests = self._param_values(outer_sql, "config_digest", params)
        outer_task_m = re.search(r"\.task_id\s*=\s*ANY\s*\(%\((\w+)\)s", outer_sql)
        outer_tasks: set[UUID] = (
            set(params[outer_task_m.group(1)]) if outer_task_m else set()
        )
        outer_pools: set[str] | None = (
            self._param_values(outer_sql, "round_pool", params)
            if "round_pool IN" in outer_sql
            else None
        )
        matched = [
            row
            for row in candidates
            if row.outcome_class in ("failed", "void")
            and (not outer_digests or row.digest in outer_digests)
            and (not outer_tasks or row.slot_task in outer_tasks)
            and (outer_pools is None or row.pool in outer_pools)
        ]
        matched.sort(key=lambda r: r.trial_id)
        return [
            (r.digest, r.slot_task, r.executed_version, r.trial_id, r.pool, r.job_id)
            for r in matched
        ]


async def _added(
    monkeypatch: pytest.MonkeyPatch,
    session: _CompiledCapture,
    source: BoardSource,
    chosen: dict[str, Any],
) -> list[tuple[str, str]]:
    """The (key, trial) of each errored attempt a board adds to *chosen* when nobody
    launched one again."""
    monkeypatch.setattr(analyze_stats, "launches", AsyncMock(return_value={}))
    before = len(chosen["trials"])
    await _add_attempts(cast(Any, session), source, chosen)
    return list(zip(chosen["configs"][before:], chosen["trials"][before:], strict=True))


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
async def test_complete_plus_partial_excludes_partial_provenance_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    added = await _added(monkeypatch, session, source, chosen)
    assert added == [(key, str(f_r1_kept))]
    assert chosen["runs"] == [POOL_R1]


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
async def test_shared_digest_per_row_runs_and_dataset_no_run_id_comparison(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    assert set(await _added(monkeypatch, session, bench_source, chosen)) == {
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
    expected_tuple = (
        "(numbered_stored_trials.config_digest, "
        "numbered_stored_trials.task_id, tasks.version) IN"
    )
    assert expected_tuple in sql
    triple_m = re.search(
        r"\(numbered_stored_trials\.config_digest,\s*"
        r"numbered_stored_trials\.task_id,\s*tasks\.version\)\s+IN\s+"
        r"\(SELECT\s+unnest\(%\((\w+)\)s[^,]+,\s*unnest\(%\((\w+)\)s[^,]+,\s*"
        r"unnest\(%\((\w+)\)s",
        sql,
    )
    assert triple_m is not None
    assert set(
        zip(
            params[triple_m.group(1)],
            params[triple_m.group(2)],
            params[triple_m.group(3)],
            strict=True,
        )
    ) == {(STD_DIGEST, T1, 1), (STD_DIGEST, T2, 1), (STD_DIGEST, T3, 1)}

    # Case 2: Disjoint windows sharing STD_DIGEST keep one highest rep (v2) when both
    # complete, while an incomplete v2 sibling leaves v1 intact.
    g1 = _model_group(GROUP_ID_1, name="V1 Only", v_from=1, v_to=1)
    g2 = _model_group(GROUP_ID_2, name="V2 Only", v_from=2, v_to=2)
    v2_partial = [
        _sample(T1, 4, digest=STD_DIGEST, pool="community", task_version=2),
        _sample(T2, 5, digest=STD_DIGEST, pool="community", task_version=2),
    ]
    incomplete_rows = _model_rows(
        [g1, g2],
        TASK_KEYS,
        {
            str(GROUP_ID_1): _scored(v1_samples, rounds=1, covered_tasks=3),
            str(GROUP_ID_2): _scored(v2_partial, rounds=0, covered_tasks=2),
        },
        {
            str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())],
            str(GROUP_ID_2): [(STD_DIGEST, _cfg_doc())],
        },
        round_group=DATASET_ID,
    )
    chosen_incomplete = _selection(
        incomplete_rows, {GROUP_ID_1: (1, 1), GROUP_ID_2: (2, 2)}
    )
    inc_keys = {m["group_id"]: m["key"] for m in chosen_incomplete["meta"]}
    creator_src = BoardSource(
        creator_scope(DATASET_ID, OWNER.user_id), runs=False, counted=sa.true()
    )
    session_inc = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "failed", f_v2, "community", JOB_R2),
        ]
    )
    failed_inc = await _failed_attempts(
        cast(Any, session_inc), creator_src, chosen_incomplete
    )
    assert [(k, t) for k, t, _ in failed_inc] == [
        (inc_keys[str(GROUP_ID_1)], str(f_v1))
    ]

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
    session_both = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "failed", f_v2, "community", JOB_R2),
        ]
    )
    failed_both = await _failed_attempts(
        cast(Any, session_both), creator_src, chosen_disjoint
    )
    # Highest-version representative (f_v2) wins ordinal 1 and matches G2 only.
    assert [(k, t) for k, t, _ in failed_both] == [
        (key_by_group[str(GROUP_ID_2)], str(f_v2))
    ]


@pytest.mark.asyncio
async def test_dataset_joint_admission_cross_digest_failed() -> None:
    """Completing B(D2, v2) never lets D1/v2 failed displace A(D1, v1) (Q6 1 & 3)."""
    g_a = _model_group(GROUP_ID_1, name="A v1", v_from=1, v_to=1)
    g_b = _model_group(GROUP_ID_2, name="B v2", v_from=2, v_to=2)
    a_samples = [
        _sample(T1, 1, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T2, 2, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T3, 3, digest=STD_DIGEST, pool="community", task_version=1),
    ]
    b_samples = [
        _sample(T1, 4, digest=ALT_DIGEST, pool="community", task_version=2),
        _sample(T2, 5, digest=ALT_DIGEST, pool="community", task_version=2),
        _sample(T3, 6, digest=ALT_DIGEST, pool="community", task_version=2),
    ]
    f_v1 = UUID("30000000-0000-0000-0000-000000000041")
    f_v2 = UUID("30000000-0000-0000-0000-000000000042")
    ds_source = BoardSource(community_scope(DATASET_ID), runs=False, counted=sa.true())

    # Control (Q6 case 3): A(D1, 1-1) alone retains f_v1.
    rows_a = _model_rows(
        [g_a],
        TASK_KEYS,
        {str(GROUP_ID_1): _scored(a_samples, rounds=1, covered_tasks=3)},
        {str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())]},
        round_group=DATASET_ID,
    )
    chosen_a = _selection(rows_a, {GROUP_ID_1: (1, 1)})
    key_a_only = chosen_a["meta"][0]["key"]
    sess_a = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "failed", f_v2, "community", JOB_R2),
        ]
    )
    assert [
        (k, t)
        for k, t, _ in await _failed_attempts(cast(Any, sess_a), ds_source, chosen_a)
    ] == [(key_a_only, str(f_v1))]

    # Q6 case 1: A(D1, 1-1) & B(D2, 2-2) complete; D1/v2 failed must not evict D1/v1.
    rows_ab = _model_rows(
        [g_a, g_b],
        TASK_KEYS,
        {
            str(GROUP_ID_1): _scored(a_samples, rounds=1, covered_tasks=3),
            str(GROUP_ID_2): _scored(b_samples, rounds=1, covered_tasks=3),
        },
        {
            str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())],
            str(GROUP_ID_2): [(ALT_DIGEST, _cfg_doc(harness="claude"))],
        },
        round_group=DATASET_ID,
    )
    chosen_ab = _selection(rows_ab, {GROUP_ID_1: (1, 1), GROUP_ID_2: (2, 2)})
    key_by_g = {m["group_id"]: m["key"] for m in chosen_ab["meta"]}
    sess_failed = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "failed", f_v2, "community", JOB_R2),
        ]
    )
    assert [
        (k, t)
        for k, t, _ in await _failed_attempts(
            cast(Any, sess_failed), ds_source, chosen_ab
        )
    ] == [(key_by_g[str(GROUP_ID_1)], str(f_v1))]


@pytest.mark.asyncio
async def test_dataset_joint_admission_cross_digest_unscored() -> None:
    """Completing B(D2, v2) never lets unscored D1/v2 displace A(D1, v1), while an
    admitted unscored v2 still suppresses v1 (Q6 case 2 / findings 2 & 7)."""
    g_a = _model_group(GROUP_ID_1, name="A v1", v_from=1, v_to=1)
    g_b = _model_group(GROUP_ID_2, name="B v2", v_from=2, v_to=2)
    a_samples = [
        _sample(T1, 1, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T2, 2, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T3, 3, digest=STD_DIGEST, pool="community", task_version=1),
    ]
    b_samples = [
        _sample(T1, 4, digest=ALT_DIGEST, pool="community", task_version=2),
        _sample(T2, 5, digest=ALT_DIGEST, pool="community", task_version=2),
        _sample(T3, 6, digest=ALT_DIGEST, pool="community", task_version=2),
    ]
    f_v1 = UUID("30000000-0000-0000-0000-000000000041")
    u_v2 = UUID("30000000-0000-0000-0000-000000000043")
    ds_source = BoardSource(community_scope(DATASET_ID), runs=False, counted=sa.true())

    rows_ab = _model_rows(
        [g_a, g_b],
        TASK_KEYS,
        {
            str(GROUP_ID_1): _scored(a_samples, rounds=1, covered_tasks=3),
            str(GROUP_ID_2): _scored(b_samples, rounds=1, covered_tasks=3),
        },
        {
            str(GROUP_ID_1): [(STD_DIGEST, _cfg_doc())],
            str(GROUP_ID_2): [(ALT_DIGEST, _cfg_doc(harness="claude"))],
        },
        round_group=DATASET_ID,
    )
    chosen_ab = _selection(rows_ab, {GROUP_ID_1: (1, 1), GROUP_ID_2: (2, 2)})
    key_by_g = {m["group_id"]: m["key"] for m in chosen_ab["meta"]}
    sess_unscored = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "unscored", u_v2, "community", JOB_R2),
        ]
    )
    assert [
        (k, t)
        for k, t, _ in await _failed_attempts(
            cast(Any, sess_unscored), ds_source, chosen_ab
        )
    ] == [(key_by_g[str(GROUP_ID_1)], str(f_v1))]

    # Sanity check for _CompiledCapture: when D1 admits v2, unscored v2 suppresses v1.
    key_a = key_by_g[str(GROUP_ID_1)]
    chosen_d1_admits_v2 = {
        "digests": {STD_DIGEST: [key_a]},
        "runs": {DATASET_ID},
        "tasks": {T1, T2, T3},
        "row_runs": {key_a: set()},
        "versions": {key_a: {(T1, 1), (T1, 2), (T2, 1), (T3, 1)}},
    }
    sess_admitted_unscored = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "unscored", u_v2, "community", JOB_R2),
        ]
    )
    assert (
        await _failed_attempts(
            cast(Any, sess_admitted_unscored), ds_source, chosen_d1_admits_v2
        )
        == []
    )


@pytest.mark.asyncio
async def test_dataset_returned_fork_executed_admission_family_rank() -> None:
    """Returned fork (executed=1, family=3) vs parent (executed=2, family=2) pins
    executed-version admission and family-version ranking (Q6 case 5 / finding 8)."""
    f_fork = UUID("30000000-0000-0000-0000-000000000051")
    f_parent = UUID("30000000-0000-0000-0000-000000000052")
    ds_source = BoardSource(community_scope(DATASET_ID), runs=False, counted=sa.true())
    rows = [
        _UngradedRow(STD_DIGEST, T1, 3, 1, "failed", f_fork, "community", JOB_R1),
        _UngradedRow(STD_DIGEST, T1, 2, 2, "failed", f_parent, "community", JOB_R2),
    ]

    # Window 1-2 admits both executed versions; fork wins ordinal 1 on family 3 > 2.
    chosen_1_2 = {
        "digests": {STD_DIGEST: ["g-fork"]},
        "runs": {DATASET_ID},
        "tasks": {T1},
        "row_runs": {"g-fork": set()},
        "versions": {"g-fork": {(T1, 1), (T1, 2)}},
    }
    sess_1_2 = _CompiledCapture(rows)
    assert [
        (k, t)
        for k, t, _ in await _failed_attempts(
            cast(Any, sess_1_2), ds_source, chosen_1_2
        )
    ] == [("g-fork", str(f_fork))]

    # Window 2-3 admits executed 2 & 3 (excluding fork's executed=1), so parent counts.
    chosen_2_3 = {
        "digests": {STD_DIGEST: ["g-parent"]},
        "runs": {DATASET_ID},
        "tasks": {T1},
        "row_runs": {"g-parent": set()},
        "versions": {"g-parent": {(T1, 2), (T1, 3)}},
    }
    sess_2_3 = _CompiledCapture(rows)
    assert [
        (k, t)
        for k, t, _ in await _failed_attempts(
            cast(Any, sess_2_3), ds_source, chosen_2_3
        )
    ] == [("g-parent", str(f_parent))]


@pytest.mark.asyncio
async def test_dataset_standard_parity_and_versionless_joint_arm() -> None:
    """Two Standard Dataset rows keep parity across digests (Q6 case 6) and a
    versionless `(task, None)` entry matches `(config_digest, task_id)` jointly."""
    d1_samples = [
        _sample(T1, 1, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T2, 2, digest=STD_DIGEST, pool="community", task_version=1),
        _sample(T3, 3, digest=STD_DIGEST, pool="community", task_version=1),
    ]
    d2_samples = [
        _sample(T1, 4, digest=ALT_DIGEST, pool="community", task_version=2),
        _sample(T2, 5, digest=ALT_DIGEST, pool="community", task_version=2),
        _sample(T3, 6, digest=ALT_DIGEST, pool="community", task_version=2),
    ]
    row1 = leaderboard_row(
        STD_DIGEST,
        _scored(d1_samples, rounds=1, covered_tasks=3),
        TASK_KEYS,
        round_group=DATASET_ID,
    )
    row2 = leaderboard_row(
        ALT_DIGEST,
        _scored(d2_samples, rounds=1, covered_tasks=3),
        TASK_KEYS,
        round_group=DATASET_ID,
    )
    chosen_std = _selection([row1, row2], None)
    f_d1_v1 = UUID("30000000-0000-0000-0000-000000000061")
    f_d1_v2 = UUID("30000000-0000-0000-0000-000000000062")
    f_d2_v2 = UUID("30000000-0000-0000-0000-000000000063")
    ds_source = BoardSource(community_scope(DATASET_ID), runs=False, counted=sa.true())
    sess_std = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_d1_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "failed", f_d1_v2, "community", JOB_R2),
            _UngradedRow(ALT_DIGEST, T1, 2, 2, "failed", f_d2_v2, "community", JOB_R2),
        ]
    )
    k_d1 = chosen_std["digests"][STD_DIGEST][0]
    k_d2 = chosen_std["digests"][ALT_DIGEST][0]
    assert sorted(
        (k, t)
        for k, t, _ in await _failed_attempts(
            cast(Any, sess_std), ds_source, chosen_std
        )
    ) == sorted([(k_d1, str(f_d1_v2)), (k_d2, str(f_d2_v2))])

    # Versionless joint arm: D1 admits (T1, 1); D2 admits (T1, None); D1/v2 stays out.
    chosen_vless = {
        "digests": {STD_DIGEST: ["k-d1"], ALT_DIGEST: ["k-d2"]},
        "runs": {DATASET_ID},
        "tasks": {T1},
        "row_runs": {"k-d1": set(), "k-d2": set()},
        "versions": {"k-d1": {(T1, 1)}, "k-d2": {(T1, None)}},
    }
    sess_vless = _CompiledCapture(
        [
            _UngradedRow(STD_DIGEST, T1, 1, 1, "failed", f_d1_v1, "community", JOB_R1),
            _UngradedRow(STD_DIGEST, T1, 2, 2, "failed", f_d1_v2, "community", JOB_R2),
            _UngradedRow(ALT_DIGEST, T1, 2, 2, "failed", f_d2_v2, "community", JOB_R2),
        ]
    )
    got_vless = await _failed_attempts(cast(Any, sess_vless), ds_source, chosen_vless)
    assert sorted((k, t) for k, t, _ in got_vless) == [
        ("k-d1", str(f_d1_v1)),
        ("k-d2", str(f_d2_v2)),
    ]
    assert (
        "(numbered_stored_trials.config_digest, numbered_stored_trials.task_id) IN"
        in sess_vless.sqls[0]
    )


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
async def test_second_complete_round_admits_round_two_and_same_pool_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 2 admits Round-2 data; real _add_attempts feeds board_inputs."""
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
    # `_add_attempts` into `board_inputs`.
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
    await _added(monkeypatch, session, source, chosen)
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
    benchmark = SimpleNamespace(
        benchmark_id=BENCHMARK_ID,
        owner_id=OWNER.user_id,
        visibility="private",
        archived_at=None,
        deletion_started_at=None,
    )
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
    markers = {"matched_intervals", "tested_leaders", "shuffled_marks"}
    markers |= {"rounded_ties"}
    assert {"full_rounds"} | markers <= set(BOARD_SECTIONS)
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
    assert built_doc["listed_sectors"] is True
    # A section the pass asks for and no build writes would rebuild on every start.
    assert "written_calls" in BOARD_SECTIONS
    assert "listed_sectors" in BOARD_SECTIONS
    parts = analyze_parts.split(built_doc)
    board_part = next(p for p in parts if p.part == analyze_parts.BOARD_PART)
    assert analyze_parts.FIRST_VIEW in BOARD_SECTIONS
    assert set(BOARD_SECTIONS) <= board_part.content.keys()
    assert board_part.content["full_rounds"] is True
    assert board_part.content["listed_sectors"] is True
    assert board_part.content["matched_intervals"] is True
    assert board_part.content["tested_leaders"] is True
    assert board_part.content["shuffled_marks"] is True
    assert board_part.content["rounded_ties"] is True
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
    assert "matched_intervals" in str(group_ds_params.values())
    assert "tested_leaders" in str(group_ds_params.values())
    assert "shuffled_marks" in str(group_ds_params.values())
    assert "rounded_ties" in str(group_ds_params.values())
    assert "retried" in str(group_ds_params.values())
    assert "complete" in str(group_ds_params.values())
    assert "!(exists(@.points))" in str(group_ds_params.values())
    # A board stored while the registry gave a time's mean lacks these `metrics` rows. A
    # plain `contains`, without the NOT, would mark each rebuilt board instead.
    median_check = r"NOT \(\(analyze_board_parts\.value\[%\((\w+)\)s\] @> %\((\w+)\)s"
    for sql, params in captured_sql:
        found = re.search(median_check, sql)
        assert found is not None
        assert params[found[1]] == "metrics"
        rows = params[found[2]]
        assert {row["config_aggregate"] for row in rows} == {"median"}
        assert {"wall_seconds", "agent_execution_seconds"} <= {r["key"] for r in rows}
    # Only a board missing the marker whose run group ran its tasks unevenly holds a
    # wrong Tools called figure: every kind of board asks for both, joined by AND.
    assert built_doc["tools_by_task"] is True
    assert "tools_by_task" not in BOARD_SECTIONS
    assert "step_rollups" not in BOARD_SECTIONS
    for sql, params in captured_sql:
        missing_steps = re.search(
            r"NOT \(\(analyze_board_parts\.value \? %\((\w+)\)s\)\) AND "
            r"\(analyze_board_parts\.value\[%\((\w+)\)s\] \? %\((\w+)\)s\)",
            " ".join(sql.split()),
        )
        assert missing_steps is not None
        assert [params[k] for k in missing_steps.groups()] == [
            "step_rollups",
            "workflow_modes",
            "multi_step",
        ]
    uneven = (
        r"NOT \(\(analyze_board_parts\.value \? %\((\w+)\)s\)\) AND \(EXISTS \(SELECT"
        r" analyze_board_cells\.config_key FROM analyze_board_cells"
        r" WHERE analyze_board_cells\.board_id = analyze_board_parts\.board_id"
        r" AND analyze_board_cells\.key = %\((\w+)\)s"
        r" GROUP BY analyze_board_cells\.config_key"
        r" HAVING min\(analyze_board_cells\.n\) != max\(analyze_board_cells\.n\)\)\)"
    )
    for sql, params in captured_sql:
        asked = re.search(uneven, " ".join(sql.split()))
        assert asked is not None
        assert [params[asked[i]] for i in (1, 2)] == ["tools_by_task", "tool_calls"]
    # A board with seats needs a rebuild if it lacks roles, comparisons, or seat scores.
    held_parts = (
        r"\(SELECT analyze_board_parts\.board_id FROM analyze_board_parts "
        r"WHERE analyze_board_parts\.part IN \(__\[POSTCOMPILE_(\w+)\]\)\)"
    )
    missing_rollup = (
        rf"OR analyze_board_parts\.board_id IN {held_parts} AND "
        rf"\(\(analyze_board_parts\.board_id NOT IN {held_parts}\) OR "
        r"NOT \(\(analyze_board_parts\.value \? %\((\w+)\)s\)\) OR "
        r"NOT \(\(analyze_board_parts\.value \? %\((\w+)\)s\)\)\)"
    )
    for sql, params in captured_sql:
        repair = re.search(missing_rollup, " ".join(sql.split()))
        assert repair is not None
        assert params[repair[1]] == ['["team_seats"]']
        assert params[repair[2]] == ['["team_roles"]']
        assert params[repair[3]] == "team_comparisons"
        assert params[repair[4]] == "team_seat_scores"
    unnamed = "$.configurations[*] ? (!(exists(@.replaced)) || !(exists(@.relaunched)))"
    assert unnamed in group_ds_params.values()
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
    # A new key would count as a change of every stored page, and move its build time.
    assert "board_computed_at" not in board_row.page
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
