"""What ingest stores of each seat's own grade, over runs, replays and regrades."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor.models.trial.paths import TrialPaths
from harbor.models.verifier.result import VerifierResult
from harbor.verifier.verifier import Verifier
from sqlalchemy.ext.asyncio import AsyncSession
from test_team_ingest_and_rubrics import (
    _direct_ingest_kwargs,
    _MockIngestSession,
    _team_payload,
)

from ge_api.db.tables import Trial
from ge_api.services import (
    owned_run_deletion,
    replacement_failure,
    results,
    soft_refusal_backfill,
)
from ge_api.services.cli_evidence_policy import numeric_rewards
from ge_api.services.cli_run_artifact_storage import historical_aggregate_payload
from ge_api.services.evaluation_config_lineage import RunTeam
from ge_api.services.history_score import history_score
from ge_core.harbor.attempt_outcome import AttemptFailure
from ge_core.harbor.team_evidence import TeamMemberEvidence

_SEATS = {"seat_scores/orchestrator": 0.0, "seat_not_used/agent1": 1}
_GRADE = {"reward": 0.5, "quality": 0.25, "seat_scores_v1": 1, **_SEATS}
_REPORT = {"contract_version": "seat_scores_v1", "status": "ok", "detail": None}
_STORED = {"orchestrator": (0.0, False), "agent1": (None, True)}


class _Session(_MockIngestSession):
    """The in-memory ingest session with both seat-grade tables; *root* makes every
    trial of its job a regrade of that one."""

    def __init__(self, root: UUID | None = None) -> None:
        """Start with no report and no seat."""
        super().__init__()
        self.root = root
        self.reports: dict[UUID, dict[str, Any]] = {}
        self.seats: dict[UUID, dict[str, tuple[float | None, bool]]] = {}

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        """Apply a seat-grade write as PostgreSQL would, the cascade included."""
        sql, bound = self._compile(stmt)
        table = getattr(getattr(stmt, "table", None), "name", "")
        if self.root and "FROM job_submissions" in sql and "retry_of_trial_id" in sql:
            lineage = SimpleNamespace(
                retry_of_trial_id=self.root,
                source_agent_job_id=None,
                source_agent_provenance={"decision": "stored"},
                source_payload=None,
                source_job_id=uuid4(),
            )
            return SimpleNamespace(one_or_none=lambda: lineage)
        if not table.startswith("trial_seat_grade"):
            return await super().execute(stmt, params)
        if isinstance(stmt, sa.Delete):
            grade = bound["grade_trial_id_1"]
            self.seats.pop(grade, None)
            if table == "trial_seat_grade_reports":
                self.reports.pop(grade, None)
        elif isinstance(stmt, sa.Update):
            changed = {key: bound[key] for key in ("status", "detail")}
            if (grade := bound["grade_trial_id_1"]) in self.reports:
                self.reports[grade] |= changed
        elif table == "trial_seat_grade_reports":
            assert bound["grade_trial_id"] not in self.reports
            self.reports[bound.pop("grade_trial_id")] = bound
        else:
            for n in range(len(bound) // 4):
                row = [
                    bound[f"{key}_m{n}"]
                    for key in ("grade_trial_id", "seat_name", "score")
                ]
                assert row[0] in self.reports
                kept = self.seats.setdefault(row[0], {})
                kept[row[1]] = (row[2], bound[f"grader_not_used_m{n}"])
        return SimpleNamespace(rowcount=1)


@pytest.fixture(autouse=True)
def _no_other_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the writes and reads around a grade that these tests do not follow."""
    for name in (
        "_intern_agent",
        "_intern_model",
        "notify_leaderboard_pages",
        "record_trial_serving_providers",
        "_regrade_source_failure",
    ):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    monkeypatch.setattr(
        results, "record_default_efforts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(results, "ask_recheck", lambda *_args: None)


async def _ingest(
    session: _Session,
    trial_id: UUID,
    rewards: object,
    evidence: results._TrialEvidence | None = None,
    **payload: Any,
) -> None:
    """Ingest one team trial graded *rewards*."""
    verifier = None if rewards is None else {"rewards": rewards}
    await results.ingest_trial_result(
        cast(AsyncSession, session),
        {**_team_payload(trial_id=trial_id), "verifier_result": verifier, **payload},
        job_id=uuid4(),
        _evidence=evidence or results._TrialEvidence(),
        **_direct_ingest_kwargs(),
    )


def _team_rows(session: _Session, trial_id: UUID) -> dict[str, float | None]:
    """The team's stored reward rows."""
    return {row["dimension"]: row["value"] for row in session.rewards[trial_id]}


def _read_by_harbor(folder: Path, rewards: object) -> dict[str, Any]:
    """*rewards* as a grader writes them, read and stored by Harbor's own code."""
    verifier = object.__new__(Verifier)
    verifier.trial_paths = TrialPaths(folder)
    path = verifier.trial_paths.reward_json_path
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(rewards))
    found = VerifierResult(rewards=verifier._parse_reward_json())
    return json.loads(found.model_dump_json())["rewards"]


async def test_a_graders_file_reaches_the_seat_tables_through_harbor(
    tmp_path: Path,
) -> None:
    """Harbor keeps every key, seats go to their own tables, the team keeps its rows,
    and the same grade read again leaves the same rows."""
    session, trial_id = _Session(), uuid4()
    for turn in ("first", "again"):
        await _ingest(session, trial_id, _read_by_harbor(tmp_path / turn, _GRADE))
        assert _team_rows(session, trial_id) == {"reward": 0.5, "quality": 0.25}
        assert session.reports == {trial_id: _REPORT}
        assert session.seats == {trial_id: _STORED}
        assert session.trials[trial_id]["grade_status"] == "complete"


async def test_a_grade_that_declares_nothing_keeps_its_slash_dimensions() -> None:
    """No declaration means no report, and clears one an earlier grade left."""
    session, trial_id = _Session(), uuid4()
    await _ingest(session, trial_id, _GRADE)
    old = {"reward": 1.0, "seat_scores/orchestrator": 0.5}
    await _ingest(session, trial_id, old)
    assert _team_rows(session, trial_id) == old
    assert (session.reports, session.seats) == ({}, {})


async def test_a_partial_replay_keeps_the_stored_seat_grades() -> None:
    """A record with no rewards says nothing about the grade stored before."""
    session, trial_id = _Session(), uuid4()
    await _ingest(session, trial_id, _GRADE)
    await _ingest(session, trial_id, None)
    assert (session.reports, session.seats) == (
        {trial_id: _REPORT},
        {trial_id: _STORED},
    )


@pytest.mark.parametrize(
    ("changed", "detail"),
    [
        ({"reward_valid": False}, "the grade is withheld"),
        (
            {"exception_info": {"exception_type": "RuntimeError"}},
            "the grade is errored",
        ),
    ],
    ids=["withheld", "failed"],
)
async def test_an_unscored_grade_has_no_seat_scores(
    changed: dict[str, Any], detail: str
) -> None:
    """The report stays to say why, where the team's own score is suppressed too."""
    session, trial_id = _Session(), uuid4()
    await _ingest(session, trial_id, _GRADE)
    await _ingest(session, trial_id, _GRADE, **changed)
    assert session.reports[trial_id] == {
        **_REPORT,
        "status": "unavailable",
        "detail": detail,
    }
    assert session.seats == {}


async def test_a_cancelled_trial_drops_its_seat_grades() -> None:
    """Cancellation owns the outcome, whatever map a partial writer left."""
    session, trial_id = _Session(), uuid4()
    await _ingest(session, trial_id, _GRADE)
    gone = results._TrialEvidence(authority="absent", reason="trial_cancelled")
    await _ingest(session, trial_id, _GRADE, gone)
    assert (session.reports, session.seats) == ({}, {})


@pytest.mark.parametrize("bad", ["seat_scores/stranger", "seat_not_used/orchestrator"])
async def test_a_malformed_declaration_leaves_the_team_grade_whole(bad: str) -> None:
    """An unknown seat or a clash stores no seat, and the team's score still counts."""
    session, trial_id = _Session(), uuid4()
    await _ingest(session, trial_id, {**_GRADE, bad: 1})
    assert session.reports[trial_id]["status"] == "malformed"
    assert session.seats == {}
    assert _team_rows(session, trial_id) == {"reward": 0.5, "quality": 0.25}
    assert session.trials[trial_id]["grade_status"] == "complete"


async def test_a_seat_named_like_a_credential_keeps_its_score() -> None:
    """The seat's row holds the redacted name, so its score is stored under that one."""
    session, trial_id, secret = _Session(), uuid4(), "ghp_" + "a" * 36
    payload = _team_payload(trial_id=trial_id)
    seats = payload["agent_result"]["metadata"]["team"]["seats"]
    seats[secret] = seats.pop("agent1")
    grade = {"reward": 1.0, "seat_scores_v1": 1, f"seat_scores/{secret}": 0.5}
    await _ingest(session, trial_id, grade, agent_result=payload["agent_result"])
    [stored] = {row["seat_name"] for row in session.team_members[trial_id]} - {
        "orchestrator"
    }
    assert secret not in stored
    assert session.reports[trial_id]["status"] == "ok"
    assert session.seats[trial_id] == {stored: (0.5, False)}


@pytest.mark.parametrize(
    ("rewards", "changed", "report", "seats"),
    [
        ({**_GRADE, "seat_scores/orchestrator": 1}, {}, "ok", (1.0, False)),
        ({"reward": 1.0}, {}, None, None),
        (
            _GRADE,
            {"exception_info": {"exception_type": "RuntimeError"}},
            "unavailable",
            None,
        ),
    ],
    ids=["scored", "without-the-contract", "failed"],
)
async def test_a_regrade_stores_its_own_seats_and_leaves_the_runs(
    monkeypatch: pytest.MonkeyPatch,
    rewards: dict[str, Any],
    changed: dict[str, Any],
    report: str | None,
    seats: tuple[float | None, bool] | None,
) -> None:
    """An added or replacing grade is checked against the run's seats, written under
    its own trial, and takes nothing from the grade before it."""
    root, regrade = uuid4(), uuid4()
    session = _Session()
    await _ingest(session, root, _GRADE)
    session.root = root
    run = RunTeam(
        members=[
            {**dict.fromkeys(m.key for m in results.MEMBER_FACTS), "seat_name": seat}
            for seat in ("orchestrator", "agent1")
        ],
        is_team=True,
    )
    monkeypatch.setattr(
        results, "load_run_teams", AsyncMock(return_value={regrade: run})
    )
    grader_only = {"agent_result": None, "agent_info": {"name": "nop"}, **changed}
    await _ingest(session, regrade, rewards, **grader_only)
    assert session.reports[root] == _REPORT and session.seats[root] == _STORED
    assert session.reports.get(regrade, {}).get("status") == report
    assert session.seats.get(regrade, {}).get("orchestrator") == seats


async def test_a_replacement_failed_later_loses_its_seat_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its rewards become errors after ingest, so its seats may not stay scored."""
    kept, failed = uuid4(), uuid4()
    session = _Session()
    for trial_id in (kept, failed):
        await _ingest(session, trial_id, _GRADE)
    monkeypatch.setattr(
        replacement_failure, "patch_payload", AsyncMock(return_value=True)
    )
    await replacement_failure._fail_one_attempt(
        cast(AsyncSession, session),
        Trial(trial_id=failed),
        AttemptFailure("agent", "agent_no_model_calls", None, False),
    )
    assert session.reports[failed]["status"] == "unavailable"
    assert session.seats == {kept: _STORED}
    assert session.reports[kept] == _REPORT


async def test_a_repaired_refusal_has_no_seat_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal's 0 replaces the grade that scored the seats, and no other grade."""
    kept, refused = uuid4(), uuid4()
    session = _Session()
    for trial_id in (kept, refused):
        await _ingest(session, trial_id, _GRADE)
    trial = Trial(trial_id=refused, harbor_payload=_team_payload(trial_id=refused))
    for name, value in (
        ("scalar", AsyncMock(side_effect=[trial, "model"])),
        ("scalars", AsyncMock(return_value=[])),
        ("flush", AsyncMock()),
        ("add", lambda _row: None),
    ):
        monkeypatch.setattr(session, name, value, raising=False)
    for name in ("_locked_submissions", "patch_payload", "backfill_evaluation_configs"):
        monkeypatch.setattr(soft_refusal_backfill, name, AsyncMock())
    error = soft_refusal_backfill.AgentSafetyRefusalError("refused")
    assert await soft_refusal_backfill._repair(
        cast(AsyncSession, session), refused, error
    )
    assert session.reports == {kept: _REPORT}
    assert session.seats == {kept: _STORED}


async def test_deleting_a_run_deletes_its_seat_grades_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The deleted run's own trials lose their seats; another run's grade stays."""
    gone, kept = uuid4(), uuid4()
    trials = {gone: uuid4(), kept: uuid4()}
    reports = set(trials.values())

    async def execute(stmt: Any) -> None:
        """Apply a seat-report delete to the trials of the job that it names."""
        table = getattr(getattr(stmt, "table", None), "name", "")
        if isinstance(stmt, sa.Delete) and table == "trial_seat_grade_reports":
            [job_id] = stmt.compile().params.values()
            reports.discard(trials[job_id])

    session = AsyncMock(execute=execute, add=lambda _row: None)
    session.scalars.return_value = []
    job = SimpleNamespace(
        job_id=gone,
        environment="docker",
        status=SimpleNamespace(value="succeeded"),
        purged_at=None,
    )
    for name, value in (
        ("lock_job_identities", set()),
        ("preview_job_ids", [gone]),
        ("_consume_preview", SimpleNamespace(job_ids=[gone])),
        ("_eligible", [job]),
        ("_children_first", [gone]),
        ("_purge_bucket", 0),
        ("_purge_local", 0),
        ("delete_job_displays", None),
        ("_record_outcome", None),
    ):
        monkeypatch.setattr(owned_run_deletion, name, AsyncMock(return_value=value))
    done = await owned_run_deletion.delete_owned_runs(
        session, "owner", "token", live_relay_store=AsyncMock(), data_root=tmp_path
    )
    assert done["deleted_job_ids"] == [gone]
    assert reports == {trials[kept]}


async def test_a_seats_use_is_stored_beside_its_lifecycle() -> None:
    """The state and its reasons reach the member row as the evidence gave them."""
    session, trial_id = _Session(), uuid4()
    seen = {"orchestrator": ("used", "turns"), "agent1": ("not_used", "not_started")}
    evidence = results._TrialEvidence(
        team_members=tuple(
            TeamMemberEvidence(seat, activity_state=state, activity_provenance=why)  # type: ignore[arg-type]
            for seat, (state, why) in seen.items()
        ),
        team_evidence_authoritative=True,
    )
    await _ingest(session, trial_id, _GRADE, evidence)
    assert {
        row["seat_name"]: (row["activity_state"], row["activity_provenance"])
        for row in session.team_members[trial_id]
    } == seen


def test_an_imported_runs_seats_are_no_criterion_and_no_point(tmp_path: Path) -> None:
    """Older imports turn each team dimension into a criterion or a point, and a
    protected one publishes only the scores it knows."""
    record = {"verifier_result": {"rewards": _GRADE}}
    (tmp_path / "verifier").mkdir()
    (tmp_path / "result.json").write_text(json.dumps(record))
    (tmp_path / "verifier" / "reward.json").write_text(json.dumps(_GRADE))
    document = historical_aggregate_payload(tmp_path)
    assert document is not None and set(json.loads(document)) == {"reward", "quality"}
    assert numeric_rewards(record) == {"reward": 0.5}
    seats = {"seat_scores_v1": 1, **_SEATS}
    details = {"quality": {"score": 0.25}}
    assert history_score({"quality": 0.25, **seats}, details, None) == (0.25, 1)
