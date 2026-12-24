"""Saved human-review results and the binding edges the other tests leave closed."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from human_review_artifact_fixtures import bundle, descriptor, digest, resolved
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Trial
from ge_api.services import human_review_artifacts as review
from ge_api.services import human_review_results as results
from ge_api.services.human_review_bindings import (
    executed_review_snapshot,
    launch_review_bindings,
)
from ge_core.ports.identity import Principal, Role

JOB = UUID("00000000-0000-0000-0000-000000000001")
TRIAL = UUID("00000000-0000-0000-0000-000000000002")
RUN_TRIAL = UUID("00000000-0000-0000-0000-000000000003")
RUN_JOB = UUID("00000000-0000-0000-0000-000000000004")
OTHER = UUID("00000000-0000-0000-0000-000000000005")
SECRET = UUID("00000000-0000-0000-0000-000000000006")
CAND = UUID("00000000-0000-0000-0000-000000000007")
HIDDEN_CAND = UUID("00000000-0000-0000-0000-000000000008")
BENCH = UUID("00000000-0000-0000-0000-000000000009")
OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
SAVED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _sql(statement: Any) -> str:
    """The statement as Postgres SQL, so a changed clause is visible."""
    return str(statement.compile(dialect=postgresql.dialect()))


def _literal(statement: Any) -> str:
    """The same SQL with bound values inlined, so a clause can be matched."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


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


def _keys(statement: Any) -> list[str | None]:
    """Column keys of the outer select, ignoring nested reads."""
    columns = getattr(statement, "selected_columns", None)
    if columns is None:
        return []
    return [getattr(column, "key", None) for column in columns]


def _kind(statement: Any, how: str) -> str:
    """Which read this statement is, from the columns it selects."""
    keys = _keys(statement)
    if how == "scalars" and keys == ["trial_id"]:
        return "visible"
    if how == "scalar" and keys == ["job_id"]:
        return "readable_job"
    if keys[:3] == ["trial_id", "run_trial_id", "job_id"]:
        return "regrade_trial"
    if keys[:3] == ["job_id", "run_trial_id", "job_id"]:
        return "regrade_job"
    if keys[:2] == ["job_id", "machine_result_role"]:
        return "roles"
    if keys == ["job_id", None]:
        return "closed"
    if "reviewer_id" in keys:
        return "decisions"
    if keys[:1] == ["candidate_id"]:
        return "candidates"
    if keys[:1] == ["key"]:
        return "tallies"
    if "scope_key" in keys:
        return "reviews"
    if keys[:2] == ["trial_id", "agent_name"]:
        return "readable"
    if "review_snapshot" in keys:
        return "imports"
    raise AssertionError(f"unclassified statement columns: {keys}")


def _reader(statement: Any) -> str:
    """Who the visibility clause names: the owner, the public, or someone else."""
    params = _params(statement)
    if any(value == "owner" for value in params.values() if isinstance(value, str)):
        return "owner"
    if any(name.startswith("user_id") for name in params):
        return "other"
    return "public"


class _Scalars:
    """The `.scalars().all()` view launch binding reads use."""

    def __init__(self, rows: list[Any]) -> None:
        """Remember the rows selected for this statement."""
        self._rows = rows

    def all(self) -> list[Any]:
        """Every scalar row."""
        return list(self._rows)


class _Result:
    """Rows a fake execute returns, by iteration, all(), or scalars()."""

    def __init__(self, rows: list[Any]) -> None:
        """Remember the rows this statement's shape selected."""
        self._rows = rows

    def all(self) -> list[Any]:
        """Every row, as SQLAlchemy's result does."""
        return list(self._rows)

    def scalars(self) -> _Scalars:
        """The same rows through the scalars view."""
        return _Scalars(self._rows)

    def __iter__(self) -> Any:
        """Iterate the same rows a direct `for` over the result sees."""
        return iter(self._rows)


def _answers() -> dict[str, list[Any]]:
    """Rows each kind of read returns when its bound ids are the ones it names."""
    return {
        "regrade_trial": [(TRIAL, RUN_TRIAL, RUN_JOB)],
        "regrade_job": [(JOB, RUN_TRIAL, RUN_JOB)],
        "roles": [(RUN_JOB, "task_score", True, True)],
        "closed": [(RUN_JOB, False)],
        "tallies": [
            (RUN_TRIAL, 1, 2, 3),
            (RUN_JOB, 1, 2, 3),
            (OTHER, 1, 2, 3),
            (SECRET, 9, 9, 9),
        ],
        "reviews": [
            (RUN_TRIAL, "bench", "acme", "one"),
            (RUN_JOB, "bench", "acme", "one"),
            (OTHER, "bench", "acme", "one"),
            (SECRET, "bench", "acme", "one"),
        ],
        "readable": [
            (RUN_TRIAL, "harbor", "1", "gpt"),
            (OTHER, "harbor", "1", "gpt"),
            (SECRET, "harbor", "1", "gpt"),
        ],
        "decisions": [
            SimpleNamespace(
                reviewer_id="rev",
                round_number=2,
                label="A",
                outcome="favorite",
                chosen=True,
                created_at=SAVED_AT,
                selected_candidate_ids=[HIDDEN_CAND, CAND],
            )
        ],
        "candidates": [(CAND, RUN_TRIAL), (HIDDEN_CAND, SECRET)],
        "imports": [
            SimpleNamespace(
                task_id=TRIAL,
                review_snapshot={"contract": {"version": 1}},
                machine_result_role="task_score",
            ),
            SimpleNamespace(
                task_id=None,
                review_snapshot={"contract": {"version": 1}},
                machine_result_role="task_score",
            ),
        ],
    }


def _rows(kind: str, statement: Any, answers: dict[str, list[Any]]) -> list[Any]:
    """Rows for this kind whose bound ids are the ones the read asked about."""
    ids = _uuids(statement)
    if kind == "regrade_trial":
        return list(answers[kind]) if TRIAL in ids else []
    if kind == "regrade_job":
        return list(answers[kind]) if JOB in ids else []
    if kind == "visible":
        if _reader(statement) == "other" or RUN_TRIAL not in ids:
            return []
        return [RUN_TRIAL]
    if kind == "roles":
        return [row for row in answers[kind] if row[0] in ids]
    if kind == "closed":
        return [row for row in answers[kind] if row[0] in ids]
    if kind == "tallies":
        return [row for row in answers[kind] if row[0] in ids]
    if kind == "reviews":
        return list(answers[kind]) if ids.intersection({RUN_TRIAL, RUN_JOB}) else []
    if kind == "readable":
        if _reader(statement) == "other":
            return []
        rows = [row for row in answers[kind] if row[0] in ids]
        if "submitted_by = 'owner'" not in _literal(statement):
            return [row for row in rows if row[0] != SECRET]
        return rows
    if kind == "decisions":
        return list(answers[kind]) if RUN_TRIAL in ids else []
    if kind == "candidates":
        return [row for row in answers[kind] if row[0] in ids]
    if kind == "readable_job":
        return [RUN_JOB] if _reader(statement) == "owner" and RUN_JOB in ids else []
    if kind == "imports":
        return list(answers[kind]) if BENCH in ids else []
    return []


class _Session:
    """A session whose reads answer from the statement's columns and bound ids."""

    def __init__(self, answers: dict[str, list[Any]] | None = None) -> None:
        """Start from the shared answers, with any replacement the test passes."""
        self.answers = _answers() if answers is None else answers
        self.calls: list[str] = []
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _Result:
        """Rows for this statement, and none when it names some other id."""
        kind = _kind(statement, "execute")
        self.calls.append(kind)
        self.statements.append(statement)
        return _Result(_rows(kind, statement, self.answers))

    async def scalars(self, statement: Any) -> list[Any]:
        """The same filter for a scalar read of visible trials."""
        kind = _kind(statement, "scalars")
        self.calls.append(kind)
        self.statements.append(statement)
        return list(_rows(kind, statement, self.answers))

    async def scalar(self, statement: Any, values: dict[str, Any]) -> Any:
        """The same filter for a single scalar job-readability lookup."""
        statement = statement.params(values)
        kind = _kind(statement, "scalar")
        self.calls.append(kind)
        self.statements.append(statement)
        rows = _rows(kind, statement, self.answers)
        return rows[0] if rows else None


def _as_session(session: object) -> AsyncSession:
    """The double, at the session type the service parameter names."""
    return cast(AsyncSession, session)


def _task(task_id: UUID = TRIAL) -> Any:
    """A task stand-in with the fields a launch binding reads."""
    return SimpleNamespace(task_id=task_id, review_metadata={}, digest="digest")


async def test_empty_keys_do_not_query() -> None:
    """An empty id set returns before any statement is built."""

    async def refuse(_statement: Any) -> None:
        """An empty read has nothing to ask the session."""
        raise AssertionError("empty keys still queried")

    session = SimpleNamespace(execute=refuse, scalars=refuse)
    assert await results.regrade_sources(_as_session(session), Trial.trial_id, []) == []
    assert await results.machine_result_roles(_as_session(session), []) == {}
    assert await results._closed_runs(_as_session(session), set()) == set()
    assert await results._tallies(_as_session(session), Trial.job_id, []) == {}
    assert await results._reviews(_as_session(session), Trial.job_id, []) == []
    assert await results._readable_runs(_as_session(session), OWNER, []) == {}


async def test_regrade_sources_name_the_run_they_grade() -> None:
    """The graded run comes back only for the trial ids the statement binds."""
    session = _Session()

    found = await results.regrade_sources(_as_session(session), Trial.trial_id, [TRIAL])
    missing = await results.regrade_sources(
        _as_session(session), Trial.trial_id, [OTHER]
    )

    assert found == [(TRIAL, RUN_TRIAL, RUN_JOB)]
    assert missing == []


def _visible_sql(session: _Session) -> str:
    """The visibility read this session ran, with its bound values inlined."""
    for kind, statement in zip(session.calls, session.statements, strict=True):
        if kind == "visible":
            return _literal(statement)
    raise AssertionError("no visibility read")


async def test_graded_runs_drop_a_run_the_reader_cannot_open() -> None:
    """Each reader keeps the run only through that reader's visibility clause."""
    owner_session, public_session, stranger_session = _Session(), _Session(), _Session()
    stranger = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
    owned = await results.graded_runs(
        _as_session(owner_session), OWNER, Trial.trial_id, [TRIAL]
    )
    public = await results.graded_runs(
        _as_session(public_session), None, Trial.trial_id, [TRIAL]
    )
    hidden = await results.graded_runs(
        _as_session(stranger_session), stranger, Trial.trial_id, [TRIAL]
    )

    assert "submitted_by = 'owner'" in _visible_sql(owner_session)
    assert "submitted_by" not in _visible_sql(public_session)
    assert "visibility = 'benchmark'" in _visible_sql(public_session)
    assert "submitted_by = 'stranger'" in _visible_sql(stranger_session)
    assert owned[TRIAL] == (RUN_TRIAL, RUN_JOB)
    assert public[TRIAL] == (RUN_TRIAL, RUN_JOB)
    assert hidden == {}


async def test_a_job_no_group_launched_has_no_role() -> None:
    """Roles come back only for the job the statement names."""
    session = _Session()

    found = await results.machine_result_roles(_as_session(session), [RUN_JOB])
    missing = await results.machine_result_roles(_as_session(session), [OTHER])

    assert found[RUN_JOB] == results.Launch("task_score", True, True)
    assert missing == {}


async def test_a_round_preparation_closed_is_not_open() -> None:
    """Every slot unavailable for good closes the launch; a false aggregate does not."""
    shut = _answers()
    shut["closed"] = [(RUN_JOB, True)]
    opened = await results.machine_result_roles(_as_session(_Session()), [RUN_JOB])
    closed = await results.machine_result_roles(_as_session(_Session(shut)), [RUN_JOB])
    absent = _answers()
    absent["closed"] = []
    held = await results.machine_result_roles(_as_session(_Session(absent)), [RUN_JOB])

    assert opened[RUN_JOB].open is True
    assert closed[RUN_JOB].open is False
    assert held[RUN_JOB].open is False


async def test_a_launch_that_is_already_shut_does_not_ask_which_slots_closed() -> None:
    """A launch that is not open never reads the preparation rows."""
    answers = _answers()
    answers["roles"] = [(RUN_JOB, "task_score", True, False)]
    session = _Session(answers)

    found = await results.machine_result_roles(_as_session(session), [RUN_JOB])

    assert found[RUN_JOB].open is False
    assert "closed" not in session.calls


def test_tied_leaders_all_lead_and_an_unchosen_review_does_not() -> None:
    """A tie names every leader; a review nobody has chosen from names none."""
    first, second = UUID(int=11), UUID(int=12)
    counts = {
        first: results.Tally(2, 2, 2),
        second: results.Tally(2, 3, 4),
    }

    assert results._leaders([{first, second}], counts) == {first, second}
    assert results._leaders([{first}], {first: results.Tally(0, 1, 2)}) == set()


def test_saved_decisions_keep_a_closed_run_reviewable() -> None:
    """A skip is saved, not decided; saved decisions keep a closed launch in review."""
    launch = results.Launch("task_score", True, False)
    skip = results._preference(launch, results.Tally(0, 0, 1))
    quiet = results._preference(launch, results.Tally(0, 0, 0))
    opted_out = results._preference(
        results.Launch("execution_integrity", False, False), results.Tally(1, 1, 1)
    )

    assert skip.review_enabled is True
    assert skip.decided_count == 0
    assert skip.preferred_count == 0
    assert quiet.review_enabled is False
    assert opted_out.review_enabled is False


async def test_tallies_keep_a_skip_out_of_the_decided_count() -> None:
    """The decided count is the non-skip count, and the select still binds versions."""
    answers = _answers()
    answers["tallies"] = [(RUN_TRIAL, 0, 0, 1)]
    session = _Session(answers)

    await results._tallies(_as_session(session), Trial.trial_id, [RUN_TRIAL])

    sql = _literal(session.statements[0])
    assert "outcome != 'skip'" in sql
    assert "shown_task_ids" in sql
    assert await results._tallies(_as_session(session), Trial.trial_id, [OTHER]) == {}


async def test_run_preferences_read_a_regrade_as_the_run_it_grades() -> None:
    """A regrade's page uses the graded run's launch, not the regrade's own job."""
    found = await results.run_preferences(_as_session(_Session()), OWNER, [JOB])

    assert found[JOB].machine_result_role == "task_score"
    assert found[JOB].preferred_count == 1
    assert found[JOB].leading is False
    assert await results.run_preferences(_as_session(_Session()), OWNER, [OTHER]) == {}


async def test_trial_preference_is_missing_when_no_group_launched_the_run() -> None:
    """A trial whose job has no launch role has no preference read."""
    found = await results.trial_preference(_as_session(_Session()), OWNER, OTHER, OTHER)

    assert found is None


async def test_trial_review_names_a_leader_the_owner_clause_opens() -> None:
    """The leader is listed only when the readable statement carries the owner
    clause."""
    session = _Session()
    page = await results.trial_review(_as_session(session), OWNER, TRIAL, JOB)
    readable = next(
        statement
        for kind, statement in zip(session.calls, session.statements, strict=True)
        if kind == "readable"
    )

    assert "submitted_by = 'owner'" in _literal(readable)
    assert page.trial_id == TRIAL
    assert page.job_id == RUN_JOB
    assert page.readable_job_id == RUN_JOB
    assert page.human_preference is not None
    assert page.human_preference.leading is False
    assert page.human_preference.preferred_count == 1
    assert [leader.trial_id for leader in page.leaders] == [SECRET]
    assert [run.trial_id for run in page.decisions[0].chosen_runs] == [
        SECRET,
        RUN_TRIAL,
    ]
    assert page.decisions[0].outcome == "favorite"


def test_a_missing_snapshot_stays_missing() -> None:
    """An absent snapshot stays absent, and freezing a real one leaves it unchanged."""
    original = {"executed_task_digest": "before", "contract": {"version": 1}}

    assert executed_review_snapshot(None, "after") is None
    frozen = executed_review_snapshot(original, "after")

    assert frozen is not None
    assert frozen["executed_task_digest"] == "after"
    assert original["executed_task_digest"] == "before"


async def test_launch_bindings_skip_a_benchmark_they_were_not_given() -> None:
    """No benchmark skips the import read; another benchmark gets no snapshot."""
    quiet = _Session()
    task = _task()

    unbound = await launch_review_bindings(_as_session(quiet), None, [task])
    other = await launch_review_bindings(_as_session(_Session()), UUID(int=8), [task])
    bound = await launch_review_bindings(_as_session(_Session()), BENCH, [task])

    assert quiet.calls == []
    assert unbound[TRIAL].snapshot is None
    assert other[TRIAL].snapshot is None
    assert bound[TRIAL].snapshot == {"contract": {"version": 1}}


async def test_launch_bindings_bind_this_benchmarks_snapshot() -> None:
    """The import statement names this benchmark, and the snapshot is a copy."""
    session = _Session()
    task = _task()

    bound = await launch_review_bindings(_as_session(session), BENCH, [task])

    assert BENCH in _uuids(session.statements[0])
    assert bound[TRIAL].machine_result_role == "task_score"
    snapshot = bound[TRIAL].snapshot
    assert snapshot is not None
    snapshot["contract"]["version"] = 2
    assert session.answers["imports"][0].review_snapshot == {"contract": {"version": 1}}


def _seal(trial: Any, result: Any) -> None:
    """Replace the sealed trial result with one boundary case."""
    (trial / "result.json").write_text(json.dumps(result))


def _retarget(output: Any, name: str, body: bytes) -> None:
    """Replace one retained member and the provenance hash that names it."""
    proof = output / "proof.json"
    provenance = json.loads(proof.read_text())
    (output / name).write_bytes(body)
    provenance["output_sha256"][name] = digest(body)
    proof.write_text(json.dumps(provenance))


def test_a_manifest_that_changes_during_the_read_is_not_missing(tmp_path, monkeypatch):
    """A sealed manifest that moves mid-read stays changed evidence."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    real_open = review._open_entry

    def open_entry(entry: Any) -> Any:
        """Open the file, and report a manifest that changed while it was read."""
        opened = real_open(entry)
        if opened is not None and entry.filename == "manifest.json":

            def changed() -> bytes | None:
                """The file moved, so the read has no stable bytes."""
                return None

            cast(Any, opened).read_exact = changed
        return opened

    monkeypatch.setattr(review, "_open_entry", open_entry)
    with pytest.raises(review.ReviewArtifactError, match="changed during") as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "changed_evidence"


def test_a_result_without_a_finish_is_not_sealed(tmp_path):
    """A list, or a result with no finish time, is not a sealed execution."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    payloads: tuple[Any, ...] = ({"agent_result": {}}, [])
    for payload in payloads:
        _seal(trial, payload)
        with pytest.raises(review.ReviewArtifactError, match="no sealed") as error:
            review.prepare_review_artifacts(source, descriptor())
        assert error.value.code == "incomplete_execution"


def test_a_malformed_step_order_is_not_a_boundary(tmp_path):
    """A step that is not a named record is not an execution order."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    steps = ([None], [{"step_name": 1, "agent_result": {}}], ["round"])
    for records in steps:
        _seal(trial, {"finished_at": "sealed", "step_results": records})
        with pytest.raises(review.ReviewArtifactError, match="malformed") as error:
            review.prepare_review_artifacts(source, descriptor())
        assert error.value.code == "invalid_boundary"


def test_a_repeated_or_nested_step_name_is_ambiguous(tmp_path):
    """Two steps with one name, or a name with two parts, is not an order."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    cases = (
        [{"step_name": "round/a", "agent_result": {}}],
        [
            {"step_name": "same", "agent_result": {}},
            {"step_name": "same", "agent_result": {}},
        ],
    )
    for records in cases:
        _seal(trial, {"finished_at": "sealed", "step_results": records})
        with pytest.raises(review.ReviewArtifactError, match="ambiguous") as error:
            review.prepare_review_artifacts(source, descriptor())
        assert error.value.code == "invalid_boundary"


def test_a_manifest_that_is_not_a_list_is_malformed(tmp_path):
    """The collection record is a list of mappings, not one object."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    (trial / "artifacts/manifest.json").write_text(json.dumps({"source": "/logs"}))
    with pytest.raises(review.ReviewArtifactError, match="malformed") as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_mapping"


def test_skipped_manifest_records_do_not_steal_the_mapping(tmp_path):
    """Records that are not this service's collection are ignored.
    The real mapping still prepares."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    valid = json.loads((trial / "artifacts/manifest.json").read_text())[0]
    records = [
        "not-a-record",
        {
            "service": "sidecar",
            "source": "/logs/artifacts",
            "destination": "artifacts/other-root",
            "type": "directory",
            "status": "ok",
        },
        {"source": 1, "destination": "artifacts/other-root", "service": None},
        {
            "source": "/logs/artifacts/.",
            "destination": "artifacts/dotted",
            "type": "directory",
            "status": "ok",
            "service": None,
        },
        {
            "source": "/elsewhere",
            "destination": "artifacts/elsewhere",
            "type": "directory",
            "status": "ok",
            "service": None,
        },
        valid,
    ]
    (trial / "artifacts/manifest.json").write_text(json.dumps(records))
    prepared = review.prepare_review_artifacts(source, descriptor())
    assert "After" in prepared.documents["revised"]
    assert prepared.files["after.htm"].raw_sha256 == digest(
        (output / "after.htm").read_bytes()
    )


def test_a_destination_outside_artifacts_is_refused(tmp_path):
    """A destination outside the retained artifacts root is not evidence."""
    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    path = trial / "artifacts/manifest.json"
    record = json.loads(path.read_text())
    record[0]["destination"] = "notes/kept"
    path.write_text(json.dumps(record))
    with pytest.raises(review.ReviewArtifactError, match="outside retained") as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_mapping"


def test_a_scrubber_that_rewrites_a_path_is_refused(tmp_path):
    """A path the scrubber would rewrite is refused instead of being renamed."""

    def rewrite(text: str) -> str:
        """Change the artifact root so the path check has a difference to see."""
        return text.replace("final", "FINAL")

    trial = tmp_path / "trial"
    bundle(trial)
    source = resolved(trial)
    with pytest.raises(review.ReviewArtifactError, match="unsafe path") as error:
        review.prepare_review_artifacts(source, descriptor(), scrubber=rewrite)
    assert error.value.code == "unsafe_path"


def test_provenance_version_must_be_one(tmp_path):
    """A later provenance version is not accepted as this contract."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    proof = output / "proof.json"
    provenance = json.loads(proof.read_text())
    provenance["version"] = 2
    proof.write_text(json.dumps(provenance))
    with pytest.raises(review.ReviewArtifactError, match="version must be 1") as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_provenance"


def test_a_provenance_digest_that_is_not_a_hash_is_malformed(tmp_path):
    """A declared digest has to be 64 hex characters before any byte is compared."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    proof = output / "proof.json"
    provenance = json.loads(proof.read_text())
    provenance["output_sha256"]["after.htm"] = "abcd"
    proof.write_text(json.dumps(provenance))
    with pytest.raises(review.ReviewArtifactError, match="malformed") as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_provenance"


def test_changes_must_be_an_object_or_array(tmp_path):
    """A JSON number is not a changes document."""
    trial = tmp_path / "trial"
    output = bundle(trial)
    source = resolved(trial)
    _retarget(output, "edits.json", b"42")
    with pytest.raises(review.ReviewArtifactError, match="object or array") as error:
        review.prepare_review_artifacts(source, descriptor())
    assert error.value.code == "invalid_changes"


async def test_review_scrubber_asks_for_this_runs_scrubber(monkeypatch):
    """No secret store keeps the shape scrub; a built one is that run's own."""
    calls: list[Any] = []
    store: Any = object()
    empty: Any = object()

    def exact(text: str) -> str:
        """The scrubber this run's store built."""
        return text

    async def run_scrubber(session: Any, secrets: Any, job_id: Any) -> Any:
        """Record the session, store and job the preparation asked for."""
        calls.append((session, secrets, job_id))
        return exact if secrets is store else None

    monkeypatch.setattr(review, "run_scrubber", run_scrubber)
    session: Any = object()
    assert await review.review_scrubber(session, None, JOB) is review.scrub
    assert calls == []
    assert await review.review_scrubber(session, store, JOB) is exact
    assert calls == [(session, store, JOB)]
    assert await review.review_scrubber(session, empty, JOB) is review.scrub
    assert calls[-1] == (session, empty, JOB)


async def test_prepare_trial_review_stops_when_the_trial_cannot_be_read(monkeypatch):
    """A missing trial returns nothing; an unreadable store stays unavailable."""
    calls: list[Any] = []
    down: Any = object()

    async def resolve(
        session: Any, principal: Any, trial_id: Any, **kwargs: Any
    ) -> Any:
        """Record the authorize arguments, then fail or report the trial missing."""
        calls.append((session, principal, trial_id, kwargs))
        if kwargs.get("storage") is down:
            raise review.LaneOutputUnavailable("bucket")
        return None

    monkeypatch.setattr(review, "resolve_trial_artifacts", resolve)
    closed = 0

    async def close() -> None:
        """Count a session close the missing and unavailable paths must not do."""
        nonlocal closed
        closed += 1

    session: Any = SimpleNamespace(close=close)
    missing = await review.prepare_trial_review_artifacts(
        session, OWNER, TRIAL, descriptor()
    )
    assert missing is None
    assert closed == 0
    assert calls[0][0] is session
    assert calls[0][1] is OWNER
    assert calls[0][2] == TRIAL
    assert calls[0][3]["secrets"] is None
    with pytest.raises(review.ReviewArtifactError, match="could not be read") as error:
        await review.prepare_trial_review_artifacts(
            session, OWNER, TRIAL, descriptor(), storage=down
        )
    assert error.value.code == "unavailable_artifacts"
    assert closed == 0
