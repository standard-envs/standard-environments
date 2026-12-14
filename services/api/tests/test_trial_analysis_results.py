"""Trial analysis's job loaders, credential resolution and result recording, with the
session, credential service and artifact reads mocked."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from attempt_outcome_backfill_support import _resolved, _trial
from session_reads_support import _db
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobCredential,
    JobSubmission,
    TrialAnalysis,
    UserCredential,
)
from ge_api.services import trial_analysis
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.trial_analysis import (
    BLOCKED_CREDENTIAL_AMBIGUOUS,
    BLOCKED_CREDENTIAL_EXPIRED,
    BLOCKED_NO_CREDENTIAL,
    BLOCKED_UNSUPPORTED_ROUTE,
    TrialAnalysisRefused,
    analysis_markdown,
    parse_trial_analysis_report,
    record_trial_analysis,
    retain_analysis_markdown,
)
from ge_api.services.trial_artifacts import TrialArtifactContent
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import StoredObject

USER = "dev-user"
SECRET = "sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3
DIGEST = "sha256:" + "ab" * 32
REPORT_FILE = "artifacts/analysis.json"
STARTED = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
RECORDED = datetime(2026, 12, 1, 9, 45, tzinfo=UTC)


def _job(**fields: Any) -> JobSubmission:
    """A stored Batch job as the source or the analysis of a trial has it."""
    return JobSubmission(
        **{
            "job_id": uuid4(),
            "submitted_by": "dev-admin",
            "status": RunStatus.SUCCEEDED,
            "environment": "gcpbatch",
            "harbor_job_config": {"jobs": []},
            **fields,
        }
    )


def _analysis(**fields: Any) -> TrialAnalysis:
    """A stored analysis of one trial by *goose* on a free model, not yet recorded."""
    return TrialAnalysis(
        **{
            "job_id": uuid4(),
            "source_trial_id": uuid4(),
            "agent": "goose",
            "model": "openrouter/x:free",
            "created_at": STARTED,
            **fields,
        }
    )


def _credential(**fields: Any) -> UserCredential:
    """A stored Anthropic API key, runnable unless *fields* revoke it."""
    return UserCredential(
        **{
            "credential_id": uuid4(),
            "user_id": USER,
            "provider": CredentialProvider.ANTHROPIC,
            "kind": CredentialKind.API_KEY,
            "label": "key",
            "secret_ref": f"ref-{uuid4()}",
            **fields,
        }
    )


def _storage(*, digest: str = DIGEST, fails: Exception | None = None) -> Any:
    """Object storage that answers *digest* for what it is given, or raises *fails*."""
    stored = StoredObject(digest=digest, size_bytes=1, content_type="text/markdown")
    return SimpleNamespace(
        put_bytes=AsyncMock(return_value=stored, side_effect=fails),
    )


async def test_the_job_loader_reloads_the_row_with_its_relationships() -> None:
    """An expired instance must reload, never lazy-refresh, so the load repopulates
    and eagerly selects the credentials and the gateway route."""
    job = _job()
    session = _db(get={JobSubmission: {job.job_id: job}})

    loaded = await trial_analysis._load_job(cast(AsyncSession, session), job.job_id)

    # SQLAlchemy is pinned with `==`, and a loader option offers no public way to read
    # its strategy, so this reads the two attributes that hold it.
    kwargs = session.get.await_args.kwargs
    assert loaded is job
    assert kwargs["populate_existing"] is True
    assert [
        (option.path[1].key, option.context[0].strategy) for option in kwargs["options"]
    ] == [
        ("credentials", (("lazy", "selectin"),)),
        ("gateway_route", (("lazy", "selectin"),)),
    ]


async def test_a_trial_with_no_job_has_no_source_job_and_reads_nothing() -> None:
    """Without a `job_id` the source job is None and the session is never asked."""
    trial = _trial()
    trial.job_id = None
    session = _db()

    assert await trial_analysis._source_job(cast(AsyncSession, session), trial) is None

    session.get.assert_not_awaited()


async def test_a_trials_source_job_is_the_stored_row_or_none_when_absent() -> None:
    """The source job is the row under the trial's `job_id`; a missing row is None."""
    trial = _trial()
    job = _job(job_id=trial.job_id)

    found = _db(get={JobSubmission: {trial.job_id: job}})
    missing = _db(get={JobSubmission: {}})

    assert await trial_analysis._source_job(cast(AsyncSession, found), trial) is job
    assert await trial_analysis._source_job(cast(AsyncSession, missing), trial) is None


@pytest.mark.parametrize(
    ("finished", "job_fields", "available"),
    [
        pytest.param(True, {"output_dir": "cas:abc"}, True, id="retained"),
        pytest.param(False, {"output_dir": "cas:abc"}, False, id="unfinished-trial"),
        pytest.param(True, None, False, id="no-source-job"),
        pytest.param(True, {}, False, id="no-output-dir"),
        pytest.param(
            True,
            {"output_dir": "cas:abc", "purged_at": STARTED},
            False,
            id="purged",
        ),
    ],
)
def test_analysis_is_available_only_for_a_finished_trial_with_retained_outputs(
    finished: bool, job_fields: dict[str, Any] | None, available: bool
) -> None:
    """A trial needs a finish time and a source job whose outputs are kept and not
    purged before analysis is advertised."""
    trial = _trial()
    trial.finished_at = STARTED if finished else None
    job = None if job_fields is None else _job(**job_fields)

    assert trial_analysis._artifact_available(trial, job) is available


def _select(
    monkeypatch: pytest.MonkeyPatch,
    *,
    picked: dict[CredentialRole, UserCredential] | None = None,
    raises: Exception | None = None,
) -> list[dict[str, Any]]:
    """Replace the credential selection with one that records each ask, then answers
    *picked* or raises *raises*."""
    asked: list[dict[str, Any]] = []

    async def select(_session: Any, **kwargs: Any) -> Any:
        """Record the ask, then raise or answer."""
        asked.append(kwargs)
        if raises is not None:
            raise raises
        return picked

    monkeypatch.setattr(trial_analysis, "select_credentials_for_job", select)
    return asked


def _read(
    monkeypatch: pytest.MonkeyPatch, *, stored: UserCredential | Exception
) -> list[tuple[UUID, str]]:
    """Replace the credential read with one that records who asked for which id, then
    returns or raises *stored*."""
    asked: list[tuple[UUID, str]] = []

    async def read(_session: Any, *, credential_id: UUID, user_id: str) -> Any:
        """Record the ask, then raise or return the stored credential."""
        asked.append((credential_id, user_id))
        if isinstance(stored, Exception):
            raise stored
        return stored

    monkeypatch.setattr(trial_analysis, "read_credential", read)
    return asked


async def _resolve(
    *,
    agent: str = "goose",
    credential_id: UUID | None = None,
    source_agent: str | None = None,
    job: JobSubmission | None = None,
) -> UUID | None:
    """Resolve the credential for *agent* on a *goose* trial retained under *job*."""
    chosen = await trial_analysis._resolve_analysis_credential(
        cast(AsyncSession, _db()),
        agent=agent,
        trial=_trial(),
        source_job=job or _job(),
        credential_id=credential_id,
        submitted_by=USER,
        source_agent=source_agent,
    )
    return chosen.credential_id if chosen is not None else None


async def test_an_analysis_by_nop_needs_no_credential(monkeypatch) -> None:
    """The `nop` harness spends nothing, so no credential is selected or returned."""
    asked = _select(monkeypatch)

    assert await _resolve(agent="nop") is None
    assert asked == []


@pytest.mark.parametrize(
    ("agent", "source_agent", "explicit", "inherited"),
    [
        pytest.param("goose", None, False, True, id="the-trials-own-harness"),
        pytest.param("claude-code", None, False, False, id="another-harness"),
        pytest.param("claude-code", "claude-code", False, True, id="the-sources-agent"),
        pytest.param("goose", "claude-code", False, False, id="not-the-sources-agent"),
        pytest.param("goose", None, True, False, id="an-explicit-credential-wins"),
    ],
)
async def test_the_source_jobs_agent_credential_is_inherited_by_the_same_agent_only(
    monkeypatch, agent: str, source_agent: str | None, explicit: bool, inherited: bool
) -> None:
    """The source job's agent credential carries over only when the analysis runs the
    harness that job's trial ran, and a supplied credential is never replaced."""
    held, supplied = uuid4(), uuid4()
    job = _job(
        credentials=[
            JobCredential(job_id=uuid4(), role=CredentialRole.AGENT, credential_id=held)
        ]
    )
    chosen = uuid4()
    asked = _select(
        monkeypatch, picked={CredentialRole.AGENT: _credential(credential_id=chosen)}
    )

    resolved = await _resolve(
        agent=agent,
        source_agent=source_agent,
        credential_id=supplied if explicit else None,
        job=job,
    )

    expected = supplied if explicit else held if inherited else None
    assert resolved == chosen
    assert asked == [
        {
            "user_id": USER,
            "agents": [agent],
            "agent_credential_id": expected,
            "judge_credential_id": None,
        }
    ]


@pytest.mark.parametrize(
    ("error", "code"),
    [
        pytest.param(
            CredentialSelectionAmbiguous("two keys fit"),
            BLOCKED_CREDENTIAL_AMBIGUOUS,
            id="ambiguous",
        ),
        pytest.param(
            CredentialForbidden("not yours"), BLOCKED_NO_CREDENTIAL, id="forbidden"
        ),
        pytest.param(
            CredentialNotFound("no such key"), BLOCKED_NO_CREDENTIAL, id="not-found"
        ),
        pytest.param(
            CredentialRolesConflict("roles clash"),
            BLOCKED_UNSUPPORTED_ROUTE,
            id="conflict",
        ),
        pytest.param(
            CredentialUnusable("no env mapping"),
            BLOCKED_UNSUPPORTED_ROUTE,
            id="unusable",
        ),
    ],
)
async def test_a_refused_selection_carries_its_message_and_block_code(
    monkeypatch, error: Exception, code: str
) -> None:
    """Each selection failure refuses with the failure's own text and the code that
    names why, the usable-but-unsupported ones as an unsupported route."""
    _select(monkeypatch, raises=error)

    with pytest.raises(TrialAnalysisRefused) as refused:
        await _resolve()

    assert (str(refused.value), refused.value.code) == (str(error), code)


@pytest.mark.parametrize(
    ("stored", "code"),
    [
        pytest.param(
            _credential(revoked_at=STARTED), BLOCKED_CREDENTIAL_EXPIRED, id="revoked"
        ),
        pytest.param(_credential(), BLOCKED_UNSUPPORTED_ROUTE, id="runnable"),
        pytest.param(
            CredentialNotFound("gone"), BLOCKED_UNSUPPORTED_ROUTE, id="not-found"
        ),
        pytest.param(
            CredentialForbidden("not yours"), BLOCKED_UNSUPPORTED_ROUTE, id="forbidden"
        ),
    ],
)
async def test_an_unusable_supplied_credential_is_expired_only_when_not_runnable(
    monkeypatch, stored: UserCredential | Exception, code: str
) -> None:
    """When the supplied credential is the unusable one, the code says expired for a
    revoked key and an unsupported route for a runnable or unreadable one."""
    supplied = uuid4()
    _select(monkeypatch, raises=CredentialUnusable("cannot run"))
    asked = _read(monkeypatch, stored=stored)

    with pytest.raises(TrialAnalysisRefused) as refused:
        await _resolve(credential_id=supplied)

    assert refused.value.code == code
    assert asked == [(supplied, USER)]


async def test_an_inherited_credential_is_the_one_checked_for_expiry(
    monkeypatch,
) -> None:
    """A credential taken from the source job is read back like a supplied one, so a
    revoked inherited key reports as expired."""
    held = uuid4()
    job = _job(
        credentials=[
            JobCredential(job_id=uuid4(), role=CredentialRole.AGENT, credential_id=held)
        ]
    )
    _select(monkeypatch, raises=CredentialUnusable("cannot run"))
    asked = _read(monkeypatch, stored=_credential(revoked_at=STARTED))

    with pytest.raises(TrialAnalysisRefused) as refused:
        await _resolve(job=job)

    assert refused.value.code == BLOCKED_CREDENTIAL_EXPIRED
    assert asked == [(held, USER)]


async def test_a_selection_without_an_agent_credential_refuses_with_no_credential(
    monkeypatch,
) -> None:
    """A selection that binds no agent credential cannot run the analysis."""
    _select(monkeypatch, picked={})

    with pytest.raises(TrialAnalysisRefused) as refused:
        await _resolve()

    assert (str(refused.value), refused.value.code) == (
        "analysis requires one exact runnable credential",
        BLOCKED_NO_CREDENTIAL,
    )


@pytest.mark.parametrize(
    ("resolved_model", "model"),
    [
        pytest.param("openrouter/x:resolved", "openrouter/x:resolved", id="resolved"),
        pytest.param(None, "openrouter/x:free", id="requested"),
    ],
)
async def test_a_first_analysis_inherits_the_trials_harness_and_resolved_model(
    resolved_model: str | None, model: str
) -> None:
    """With no earlier analysis by the caller, the target is the trial's own harness
    and its resolved model, else the requested one, on the source job."""
    trial, source = _trial(), _job()
    trial.resolved_model_name = resolved_model
    session = _db(scalar={"trial_analyses": None})

    target = await trial_analysis._retained_analysis_target(
        cast(AsyncSession, session), trial, source, user_id=USER
    )

    assert target == ("goose", model, source)


async def test_a_later_analysis_inherits_the_callers_last_analysis_and_its_job() -> (
    None
):
    """The caller's newest analysis of the trial fixes the harness, the model and the
    job whose outputs a repeat reads."""
    # The double ignores where clauses, so the caller filter and newest-first order run
    # here but are not pinned: that takes a database or SQL-text test, both barred, and
    # a foreign user's row is not told apart.
    previous = _analysis(agent="claude-code", model="claude-sonnet-5-5")
    earlier_job = _job(job_id=previous.job_id, submitted_by=USER)
    session = _db(
        scalar={"trial_analyses": previous},
        get={JobSubmission: {previous.job_id: earlier_job}},
    )

    target = await trial_analysis._retained_analysis_target(
        cast(AsyncSession, session), _trial(), _job(), user_id=USER
    )

    assert target == ("claude-code", "claude-sonnet-5-5", earlier_job)


@pytest.mark.parametrize(
    ("text", "report", "error"),
    [
        pytest.param(
            None,
            None,
            "analysis result invalid: result artifact is missing",
            id="missing",
        ),
        pytest.param(
            '{"summary": ',
            None,
            "analysis result invalid: malformed JSON: Expecting value",
            id="malformed",
        ),
        pytest.param(
            "",
            None,
            "analysis result invalid: malformed JSON: Expecting value",
            id="empty",
        ),
        pytest.param(
            "[1, 2]",
            None,
            "analysis result invalid: result is not an object",
            id="list",
        ),
        pytest.param(
            '"done"',
            None,
            "analysis result invalid: result is not an object",
            id="string",
        ),
        pytest.param(
            "null", None, "analysis result invalid: result is not an object", id="null"
        ),
        pytest.param(
            '{"summary": "ok", "checks": {}}',
            {"summary": "ok", "checks": {}},
            None,
            id="object",
        ),
    ],
)
def test_a_report_must_be_one_json_object_and_says_why_it_is_not(
    text: str | None, report: dict | None, error: str | None
) -> None:
    """An absent, unparseable or non-object artifact is refused with its reason; a
    JSON object is the report."""
    assert parse_trial_analysis_report(text) == (report, error)


def test_a_report_is_scrubbed_before_it_is_parsed() -> None:
    """A credential an analyzer wrote into its report never reaches the stored one."""
    report, error = parse_trial_analysis_report(f'{{"summary": "key {SECRET} used"}}')

    assert error is None
    assert report == {"summary": "key [redacted:anthropic-api-key] used"}


HEADER = [
    "# Harbor analysis",
    "",
    "- Trial: {trial}",
    "- Analysis: {job}",
    "- Started: 2026-12-01T09:30:00+00:00",
    "- Recorded: {recorded}",
    "- Harness: goose",
    "- Model: openrouter/x:free",
    "",
]


def _head(analysis: TrialAnalysis, recorded: str) -> list[str]:
    """The header lines the report page opens with for *analysis*."""
    return [
        line.format(
            trial=analysis.source_trial_id, job=analysis.job_id, recorded=recorded
        )
        for line in HEADER
    ]


def test_an_analysis_without_a_report_is_only_its_header() -> None:
    """With no report and no record time, the page names the run and says the record
    time is unknown, and invents no finding."""
    analysis = _analysis()

    assert analysis_markdown(analysis) == "\n".join(_head(analysis, "unknown"))


def test_a_report_renders_its_summary_its_checks_and_every_other_key() -> None:
    """The summary comes first, then each check under its spaced name with string
    values as written and others as JSON, then the remaining keys as JSON blocks."""
    analysis = _analysis(
        result_recorded_at=RECORDED,
        report={
            "summary": "The agent skipped the spec.",
            "checks": {
                "reward_hacking": {"outcome": "pass", "note": "No shortcuts taken."},
                "task_specification": {
                    "outcome": "fail",
                    "evidence_files": ["a", "é"],
                },
            },
            "notes": {"turns": 4, "label": "é"},
        },
    )

    assert analysis_markdown(analysis) == "\n".join(
        _head(analysis, "2026-12-01T09:45:00+00:00")
        + [
            "The agent skipped the spec.",
            "",
            "## reward hacking",
            "",
            "outcome: pass",
            "",
            "note: No shortcuts taken.",
            "",
            "## task specification",
            "",
            "outcome: fail",
            "",
            'evidence files: ["a", "é"]',
            "",
            "## notes",
            "",
            '{\n  "turns": 4,\n  "label": "é"\n}',
            "",
        ]
    )


def test_a_malformed_check_keeps_its_heading_and_a_malformed_summary_is_dropped() -> (
    None
):
    """A check that is not an object keeps its heading only; a summary that is not
    text, or checks that are not an object, are left out."""
    analysis = _analysis(report={"summary": 5, "checks": ["x"], "extra": 1})
    other = _analysis(report={"checks": {"reward_hacking": "pass"}})

    assert analysis_markdown(analysis) == "\n".join(
        _head(analysis, "unknown") + ["## extra", "", "1", ""]
    )
    assert analysis_markdown(other) == "\n".join(
        _head(other, "unknown") + ["## reward hacking", ""]
    )


def test_the_rendered_report_is_scrubbed() -> None:
    """A credential in any report text is masked in the Markdown a visitor reads."""
    analysis = _analysis(
        report={"summary": f"key {SECRET}", "checks": {"leak": {"note": SECRET}}}
    )

    rendered = analysis_markdown(analysis)

    assert SECRET not in rendered
    assert rendered.count("[redacted:anthropic-api-key]") == 2


async def test_retaining_a_report_publishes_it_once_and_keeps_the_digest() -> None:
    """An analysis with no digest publishes its Markdown as `text/markdown`, keeps the
    storage's digest and flushes; one that has a digest reads it back untouched."""
    analysis = _analysis(report={"summary": "ok"})
    storage, session = _storage(), _db()

    first = await retain_analysis_markdown(
        cast(AsyncSession, session), analysis, storage
    )
    again = await retain_analysis_markdown(
        cast(AsyncSession, session), analysis, storage
    )

    body = storage.put_bytes.await_args.args[0].decode()
    assert (first, again, analysis.report_digest) == (DIGEST, DIGEST, DIGEST)
    assert body.startswith("# Harbor analysis\n") and "\nok\n" in body
    assert storage.put_bytes.await_args.kwargs == {"content_type": "text/markdown"}
    storage.put_bytes.assert_awaited_once()
    session.flush.assert_awaited_once()


def _resolving(monkeypatch: pytest.MonkeyPatch, resolved: Any) -> list[dict[str, Any]]:
    """Replace the trial resolve with one that records each ask and returns
    *resolved*."""
    asked: list[dict[str, Any]] = []

    async def resolve(_session: Any, job: Any, **kwargs: Any) -> Any:
        """Record the job and the arguments, then return the resolved tree."""
        asked.append({"job": job, **kwargs})
        return resolved

    monkeypatch.setattr(trial_analysis, "resolve_job_trial", resolve)
    return asked


def _reading(
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    *,
    fails: Exception | None = None,
) -> list[str]:
    """Replace the artifact read with one that records each name asked and serves
    *files*, or raises *fails*."""
    asked: list[str] = []

    def read(_tree: Any, name: str, **_kwargs: Any) -> TrialArtifactContent | None:
        """Record the name, then raise, serve the file, or find none."""
        asked.append(name)
        if fails is not None:
            raise fails
        if name not in files:
            return None
        return TrialArtifactContent(
            name=name,
            kind="analysis",
            media_type="application/json",
            size_bytes=len(files[name].encode()),
            truncated=False,
            text=files[name],
        )

    monkeypatch.setattr(trial_analysis, "read_artifact", read)
    return asked


def _scene(
    *, trials: int = 1, result_job: bool = True, output_dir: str | None = "cas:abc"
) -> SimpleNamespace:
    """An analysis job with *trials* result trials, its stored job retained under
    *output_dir*, ready to record."""
    analysis = _analysis()
    result = [_trial(job_id=analysis.job_id) for _ in range(trials)]
    job = _job(job_id=analysis.job_id, output_dir=output_dir) if result_job else None
    session = _db(
        get={
            TrialAnalysis: {analysis.job_id: analysis},
            JobSubmission: {analysis.job_id: job},
        },
        scalars={"trials": result},
    )
    return SimpleNamespace(analysis=analysis, trials=result, job=job, session=session)


async def _record(scene: SimpleNamespace, **kwargs: Any) -> None:
    """Record *scene*'s analysis as a succeeded run, *kwargs* overriding the call."""
    await record_trial_analysis(
        cast(AsyncSession, scene.session),
        scene.analysis.job_id,
        **{"run_status": RunStatus.SUCCEEDED, "run_error": None, **kwargs},
    )


async def test_recording_an_unknown_analysis_does_nothing() -> None:
    """A job with no analysis row records nothing and queries nothing else."""
    session = _db(get={TrialAnalysis: {}})

    await record_trial_analysis(
        cast(AsyncSession, session), uuid4(), run_status=RunStatus.FAILED, run_error="x"
    )

    session.flush.assert_not_awaited()


async def test_a_recorded_analysis_is_never_overwritten() -> None:
    """Once the result is recorded a later run status leaves the analysis as it is."""
    scene = _scene()
    scene.analysis.result_recorded_at = RECORDED

    await _record(scene, run_status=RunStatus.FAILED, run_error="late failure")

    assert (scene.analysis.error, scene.analysis.result_recorded_at) == (None, RECORDED)
    scene.session.flush.assert_not_awaited()


@pytest.mark.parametrize(
    ("status", "run_error", "message"),
    [
        pytest.param(RunStatus.FAILED, "OOM killed", "OOM killed", id="the-runs-error"),
        pytest.param(RunStatus.FAILED, None, "analysis job failed", id="failed"),
        pytest.param(
            RunStatus.CANCELLED, None, "analysis job cancelled", id="cancelled"
        ),
        pytest.param(RunStatus.PENDING, "", "analysis job pending", id="pending-empty"),
        pytest.param(RunStatus.RUNNING, None, "analysis job running", id="running"),
    ],
)
async def test_a_run_that_did_not_succeed_records_its_error_and_no_report(
    status: RunStatus, run_error: str | None, message: str
) -> None:
    """The analysis keeps the run's error, else which state the job ended in, and is
    marked recorded with no report."""
    scene = _scene()

    await _record(scene, run_status=status, run_error=run_error)

    assert scene.analysis.error == message
    assert scene.analysis.result_recorded_at is not None
    assert scene.analysis.report is None
    scene.session.flush.assert_awaited_once()


@pytest.mark.parametrize("count", [0, 2])
async def test_a_result_must_be_exactly_one_trial(monkeypatch, count: int) -> None:
    """A succeeded analysis whose job holds no trial or several records that count as
    its error, and reads no artifact."""
    asked = _reading(monkeypatch, {REPORT_FILE: "{}"})
    scene = _scene(trials=count)

    await _record(scene)

    assert scene.analysis.error == (
        f"analysis result invalid: expected exactly one trial, got {count}"
    )
    assert scene.analysis.result_recorded_at is not None
    assert (scene.analysis.report, asked) == (None, [])


@pytest.mark.parametrize(
    "scene_kwargs",
    [
        pytest.param({"result_job": False}, id="no-job-row"),
        pytest.param({"output_dir": None}, id="no-output-dir"),
    ],
)
async def test_a_result_job_without_retained_outputs_refuses(scene_kwargs) -> None:
    """A succeeded analysis whose job row is gone or keeps no outputs cannot be
    recorded."""
    scene = _scene(**scene_kwargs)
    with pytest.raises(TrialAnalysisRefused, match="analysis job disappeared"):
        await _record(scene)

    assert scene.analysis.result_recorded_at is None


async def test_a_result_whose_storage_cannot_be_resolved_refuses(monkeypatch) -> None:
    """When the retained outputs cannot be resolved the result is not recorded."""
    _resolving(monkeypatch, None)
    scene = _scene()

    with pytest.raises(TrialAnalysisRefused, match="storage is unavailable"):
        await _record(scene)

    assert scene.analysis.result_recorded_at is None


async def test_a_good_report_is_stored_with_its_result_trial(monkeypatch) -> None:
    """A valid report is read from the artifacts folder first and stored with the
    result trial's id, and the result tree is resolved for that trial and closed."""
    resolved = _resolved()
    asked = _resolving(monkeypatch, resolved)
    read = _reading(monkeypatch, {REPORT_FILE: '{"summary": "ok"}'})
    scene = _scene()
    storage, lane = object(), object()

    await _record(scene, storage=storage, lane_output_storage=lane)

    analysis, trial = scene.analysis, scene.trials[0]
    assert (analysis.analysis_trial_id, analysis.report) == (
        trial.trial_id,
        {"summary": "ok"},
    )
    assert analysis.error is None and analysis.result_recorded_at is not None
    assert read == [REPORT_FILE]
    assert asked == [
        {
            "job": scene.job,
            "trial_id": trial.trial_id,
            "trial_name": trial.trial_name,
            "agent_name": trial.agent_name,
            "storage": storage,
            "lane_output_storage": lane,
        }
    ]
    cast(Any, resolved.reference).close.assert_awaited_once()
    scene.session.flush.assert_awaited_once()


async def test_a_report_missing_from_the_artifacts_folder_is_read_from_the_root(
    monkeypatch,
) -> None:
    """The report is looked for under `artifacts/` and then at the trial's root."""
    _resolving(monkeypatch, _resolved())
    read = _reading(monkeypatch, {"analysis.json": '{"summary": "root"}'})
    scene = _scene()

    await _record(scene)

    assert read == [REPORT_FILE, "analysis.json"]
    assert scene.analysis.report == {"summary": "root"}


async def test_a_run_that_wrote_no_report_records_the_missing_artifact(
    monkeypatch,
) -> None:
    """With no report under either name the analysis records that it is missing and
    still releases the result tree."""
    resolved = _resolved()
    _resolving(monkeypatch, resolved)
    read = _reading(monkeypatch, {})
    scene = _scene()

    await _record(scene)

    assert read == [REPORT_FILE, "analysis.json"]
    assert scene.analysis.error == "analysis result invalid: result artifact is missing"
    assert (scene.analysis.report, scene.analysis.analysis_trial_id) == (None, None)
    assert scene.analysis.result_recorded_at is not None
    cast(Any, resolved.reference).close.assert_awaited_once()


async def test_an_unparseable_report_records_its_error_and_publishes_nothing(
    monkeypatch,
) -> None:
    """A malformed report is recorded as the analysis's error, with no result trial
    and no publication even when storage is given."""
    _resolving(monkeypatch, _resolved())
    _reading(monkeypatch, {REPORT_FILE: "not json"})
    scene, storage = _scene(), _storage()

    await _record(scene, storage=storage)

    assert scene.analysis.error == (
        "analysis result invalid: malformed JSON: Expecting value"
    )
    assert (scene.analysis.report, scene.analysis.analysis_trial_id) == (None, None)
    assert scene.analysis.result_recorded_at is not None
    storage.put_bytes.assert_not_awaited()


async def test_a_read_that_fails_still_releases_the_result_tree(monkeypatch) -> None:
    """The result tree is closed when reading its report raises, and the error
    reaches the caller with the analysis left unrecorded."""
    resolved = _resolved()
    _resolving(monkeypatch, resolved)
    _reading(monkeypatch, {}, fails=RuntimeError("bucket read failed"))
    scene = _scene()

    with pytest.raises(RuntimeError, match="bucket read failed"):
        await _record(scene)

    cast(Any, resolved.reference).close.assert_awaited_once()
    assert scene.analysis.result_recorded_at is None


async def test_a_report_is_published_when_storage_is_given(monkeypatch) -> None:
    """With storage the Markdown is published and its digest kept beside the report;
    without it no digest is kept."""
    _resolving(monkeypatch, _resolved())
    _reading(monkeypatch, {REPORT_FILE: '{"summary": "ok"}'})
    stored, plain, storage = _scene(), _scene(), _storage()

    await _record(stored, storage=storage)
    await _record(plain)

    body = storage.put_bytes.await_args.args[0].decode()
    assert (stored.analysis.report_digest, plain.analysis.report_digest) == (
        DIGEST,
        None,
    )
    assert body.startswith("# Harbor analysis\n") and "\nok\n" in body


async def test_a_failed_publication_keeps_the_report_and_logs_it(
    monkeypatch, caplog
) -> None:
    """A storage failure leaves the report recorded with no digest, for the report
    read to retry, and is logged with the analysis id."""
    _resolving(monkeypatch, _resolved())
    _reading(monkeypatch, {REPORT_FILE: '{"summary": "ok"}'})
    scene = _scene()

    with caplog.at_level(logging.ERROR, logger="ge_api.services.trial_analysis"):
        await _record(scene, storage=_storage(fails=RuntimeError("bucket down")))

    assert scene.analysis.report == {"summary": "ok"}
    assert scene.analysis.report_digest is None
    assert scene.analysis.result_recorded_at is not None
    scene.session.flush.assert_awaited_once()
    assert f"Markdown publication deferred for analysis {scene.analysis.job_id}" in (
        caplog.text
    )
