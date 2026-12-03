"""Queueing a trial analysis: the duplicate check, its funding route and the rows it
adds, with the session, credential service and job admission mocked."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from session_reads_support import _db
from sqlalchemy.ext.asyncio import AsyncSession
from trial_analysis_support import (
    STARTED,
    USER,
    _analysis,
    _credential,
    _job,
    _route,
    _source,
    _trial_of,
)

from ge_api.db.tables import JobCredential, JobSubmission, Trial, TrialAnalysis
from ge_api.services import jobs as jobs_service
from ge_api.services import trial_analysis
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.trial_analysis import (
    BLOCKED_ARTIFACT_UNAVAILABLE,
    BLOCKED_CREDENTIAL_AMBIGUOUS,
    BLOCKED_CREDENTIAL_EXPIRED,
    BLOCKED_MODEL_UNKNOWN,
    BLOCKED_NO_CREDENTIAL,
    BLOCKED_UNSUPPORTED_ROUTE,
    TRIAL_ANALYZE_KIND,
    TrialAnalysisRefused,
    enqueue_trial_analysis,
)
from ge_core.models.credential import CredentialProvider, CredentialRole
from ge_core.ports.meter import CeilingDecision, SpendRefused
from ge_core.ports.runner import RunStatus

MODEL = "openrouter/x:free"
ESTIMATE = 1.25
PROTOCOL = "openai_compatible"


def _running(
    agent_keys: Sequence[UUID] = (), **job_fields: Any
) -> tuple[TrialAnalysis, JobSubmission]:
    """A running analysis by goose on the free model and its stored job, which holds a
    binding to each key in *agent_keys*."""
    analysis = _analysis()
    job = _job(
        **{
            "job_id": analysis.job_id,
            "status": RunStatus.RUNNING,
            "submitted_by": USER,
            **job_fields,
        }
    )
    # Production binds a key through the job's relationship, so the row names that job.
    job.credentials.extend(
        JobCredential(
            job_id=job.job_id, role=CredentialRole.AGENT, credential_id=credential_id
        )
        for credential_id in agent_keys
    )
    return analysis, job


def _scene(
    *,
    source_fields: dict[str, Any] | None = None,
    active: TrialAnalysis | None = None,
    previous: TrialAnalysis | None = None,
    jobs: tuple[JobSubmission, ...] = (),
    **trial_fields: Any,
) -> SimpleNamespace:
    """A finished trial of a retained job as the session reads it, with *active* and
    *previous* analyses; `events` records each add and flush in order."""
    source = _source(**(source_fields or {}))
    trial = _trial_of(source, **trial_fields)
    events: list[Any] = []
    session = _db(
        get={
            Trial: {trial.trial_id: trial},
            JobSubmission: {job.job_id: job for job in (source, *jobs)},
        }
    )
    # Both reads select whole TrialAnalysis rows, so a column key cannot tell them
    # apart; they answer in call order, and `_bound` reads the scope each one binds.
    session.scalar = AsyncMock(side_effect=[active, previous])
    session.add = MagicMock(side_effect=events.append)
    session.flush = AsyncMock(side_effect=lambda: events.append("flush"))
    return SimpleNamespace(session=session, trial=trial, source=source, events=events)


def _proof(protocol: str = PROTOCOL) -> SimpleNamespace:
    """What the registry says delivers a platform or self-hosted model."""
    channel = SimpleNamespace(as_mapping=lambda: {"channel": "platform"})
    return SimpleNamespace(
        protocol=SimpleNamespace(value=protocol),
        delivery=lambda: channel,
        harbor_model="harbor/platform",
    )


def _registry(proof: SimpleNamespace) -> SimpleNamespace:
    """A harness registry whose self-hosted and platform plans both give *proof*."""
    return SimpleNamespace(
        self_hosted_plan=MagicMock(return_value=proof),
        platform_litellm_plan=MagicMock(return_value=proof),
    )


def _intent() -> SimpleNamespace:
    """A BYOK admission intent: its route row, delivery channel and Harbor model."""
    channel = SimpleNamespace(as_mapping=lambda: {"channel": "byok"})
    return SimpleNamespace(
        route_row=MagicMock(return_value=_route(credential_id=uuid4())),
        plan=SimpleNamespace(channel=channel, harbor_model="harbor/byok"),
    )


def _admission(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Replace what enqueue borrows from job admission, the spend gate and the
    credential service with mocks that succeed; a test overrides what it exercises."""
    key = _credential()
    fakes = SimpleNamespace(
        key=key,
        estimate=MagicMock(return_value=ESTIMATE),
        ceiling=AsyncMock(),
        byok=AsyncMock(return_value=_intent()),
        retry=AsyncMock(return_value=_route(protocol=PROTOCOL, model="openai/gpt-x")),
        readmit=AsyncMock(),
        select=AsyncMock(return_value={CredentialRole.AGENT: key}),
        read=AsyncMock(return_value=_credential()),
    )
    monkeypatch.setattr(jobs_service, "estimate_task_job_usd", fakes.estimate)
    monkeypatch.setattr(jobs_service, "_litellm_byok_intent", fakes.byok)
    monkeypatch.setattr(jobs_service, "_retry_gateway_route", fakes.retry)
    monkeypatch.setattr(jobs_service, "_readmit_self_hosted_route", fakes.readmit)
    monkeypatch.setattr(trial_analysis, "enforce_ceiling", fakes.ceiling)
    monkeypatch.setattr(trial_analysis, "select_credentials_for_job", fakes.select)
    monkeypatch.setattr(trial_analysis, "read_credential", fakes.read)
    return fakes


async def _enqueue(scene: SimpleNamespace, **kwargs: Any) -> TrialAnalysis:
    """Queue an analysis of the scene's trial for USER, *kwargs* overriding the call."""
    return await enqueue_trial_analysis(
        cast(AsyncSession, scene.session),
        scene.trial,
        **{
            "agent": None,
            "model": None,
            "credential_id": None,
            "submitted_by": USER,
            "environment": "gcpbatch",
            # `enforce_ceiling` runs once before the route branch, so every route
            # reaches it; a test that skips `_admission` fails on this bare meter.
            "meter": object(),
            **kwargs,
        },
    )


def _scopes(args: tuple[Any, ...]) -> list[str]:
    """The advisory-lock scopes among the bind parameters of one `execute` call."""
    return [params["scope"] for params in args[1:]]


def _bound(ask: Any) -> list[Any]:
    """The values the statement of one `session.scalar` call binds, in clause order."""
    return list(ask.args[0].compile().params.values())


def _job_row(scene: SimpleNamespace) -> JobSubmission:
    """The analysis job row the scene's enqueue added."""
    return cast(JobSubmission, scene.events[0])


@pytest.mark.parametrize("gone", ["before-lock", "after-lock"])
async def test_a_source_trial_that_is_gone_is_refused(gone) -> None:
    """A trial the session cannot reload, before or after its job is locked, is
    refused."""
    scene = _scene()
    found = [scene.trial, None] if gone == "after-lock" else [None]
    scene.session.get = AsyncMock(side_effect=found)

    with pytest.raises(TrialAnalysisRefused, match="no longer recorded"):
        await _enqueue(scene)

    assert scene.events == []


async def test_an_unfinished_trial_is_refused() -> None:
    """Only a finished trial can be analyzed."""
    scene = _scene(finished_at=None)

    with pytest.raises(TrialAnalysisRefused, match="only completed trials"):
        await _enqueue(scene)

    assert scene.events == []


@pytest.mark.parametrize(
    ("trial_fields", "source_fields"),
    [
        pytest.param({"job_id": None}, {}, id="no-source-job"),
        pytest.param({"job_id": uuid4()}, {}, id="source-row-gone"),
        pytest.param({}, {"purged_at": STARTED}, id="purged"),
        pytest.param({}, {"output_dir": None}, id="no-outputs"),
    ],
)
async def test_a_source_without_retained_outputs_is_refused_before_the_lock(
    trial_fields, source_fields
) -> None:
    """A trial whose source job is missing, purged or without outputs is refused as
    artifact-unavailable, without taking the advisory lock."""
    scene = _scene(source_fields=source_fields, **trial_fields)

    with pytest.raises(TrialAnalysisRefused) as refused:
        await _enqueue(scene)

    assert refused.value.code == BLOCKED_ARTIFACT_UNAVAILABLE
    taken = [
        s for ask in scene.session.execute.await_args_list for s in _scopes(ask.args)
    ]
    assert taken == []


async def test_the_trial_is_locked_by_its_id_before_the_duplicate_check() -> None:
    """The advisory lock names this trial and is taken before the duplicate check, so
    two launches for it queue behind each other."""
    active, job = _running()
    scene = _scene(active=active, jobs=(job,))
    order: list[str] = []
    execute, scalar = scene.session.execute, scene.session.scalar

    async def locked(*args: Any, **kwargs: Any) -> Any:
        """Record each lock's scope, then answer as the session would."""
        order.extend(f"lock {scope}" for scope in _scopes(args))
        return await execute(*args, **kwargs)

    async def checked(*args: Any, **kwargs: Any) -> Any:
        """Record the duplicate check, then answer as the session would."""
        order.append("duplicate check")
        return await scalar(*args, **kwargs)

    scene.session.execute, scene.session.scalar = locked, checked

    await _enqueue(scene)

    assert order == [f"lock trial-analysis:{scene.trial.trial_id}", "duplicate check"]


async def test_the_duplicate_check_reads_only_this_trials_live_analyses() -> None:
    """The duplicate check binds this trial's id and only the pending and running
    states, so another trial's or a finished analysis is never returned."""
    active, job = _running()
    scene = _scene(active=active, jobs=(job,))

    await _enqueue(scene)

    bound = _bound(scene.session.scalar.await_args_list[0])
    assert scene.trial.trial_id in bound
    assert [RunStatus.PENDING, RunStatus.RUNNING] in bound


async def test_a_running_analysis_is_returned_when_nothing_is_asked_for(
    monkeypatch,
) -> None:
    """With no agent, model or key asked for, the running analysis is the answer and
    nothing is estimated or queued."""
    admission = _admission(monkeypatch)
    active, job = _running()
    scene = _scene(active=active, jobs=(job,))

    queued = await _enqueue(scene)

    assert queued is active
    assert scene.events == []
    admission.estimate.assert_not_called()


@pytest.mark.parametrize(
    "asked",
    [
        pytest.param({"agent": "claude-code"}, id="agent"),
        pytest.param({"model": "other/model"}, id="model"),
    ],
)
async def test_a_different_agent_or_model_than_the_running_analysis_is_refused(
    monkeypatch, asked
) -> None:
    """A launch that names another agent or model than the running one is refused."""
    _admission(monkeypatch)
    active, job = _running()
    scene = _scene(active=active, jobs=(job,))

    with pytest.raises(TrialAnalysisRefused, match="different agent or model"):
        await _enqueue(scene, **asked)

    assert scene.events == []


@pytest.mark.parametrize(
    ("asked", "kept"),
    [
        pytest.param(None, True, id="none-asked"),
        pytest.param("stored", True, id="same-key"),
        pytest.param("other", False, id="other-key"),
    ],
)
@pytest.mark.parametrize("agent", [None, "goose"])
async def test_a_gateway_analysis_is_kept_only_for_its_own_key(
    monkeypatch, asked, kept, agent
) -> None:
    """A running gateway analysis is returned unless the launch names a different
    credential than its route holds, whether or not it also names the agent."""
    _admission(monkeypatch)
    held = uuid4()
    named = {"stored": held, "other": uuid4(), None: None}[asked]
    active, job = _running(gateway_route=_route(credential_id=held))
    scene = _scene(active=active, jobs=(job,))

    if kept:
        assert await _enqueue(scene, agent=agent, credential_id=named) is active
    else:
        with pytest.raises(TrialAnalysisRefused, match="different credential"):
            await _enqueue(scene, agent=agent, credential_id=named)


async def test_a_key_named_alone_is_checked_against_the_running_analysis(
    monkeypatch,
) -> None:
    """A launch that names only a key is checked for the running analysis's agent, and
    that analysis is the answer when the service picks the same key."""
    admission = _admission(monkeypatch)
    held = uuid4()
    admission.select.return_value = {
        CredentialRole.AGENT: _credential(credential_id=held)
    }
    active, job = _running([held])
    scene = _scene(active=active, jobs=(job,))

    assert await _enqueue(scene, credential_id=held) is active

    ask = admission.select.await_args.kwargs
    assert (ask["agents"], ask["agent_credential_id"]) == (["goose"], held)


@pytest.mark.parametrize(
    ("submitter", "read", "asked"),
    [
        pytest.param(USER, {}, "held", id="own-healthy-key"),
        pytest.param(USER, {"revoked_at": STARTED}, None, id="own-revoked-key"),
        pytest.param(USER, CredentialNotFound("gone"), None, id="own-key-gone"),
        pytest.param(USER, CredentialForbidden("not yours"), None, id="own-key-barred"),
        pytest.param("someone-else", {}, None, id="another-callers-job"),
    ],
)
async def test_a_running_key_analysis_asks_for_the_key_it_runs_on(
    monkeypatch, submitter, read, asked
) -> None:
    """A launch that names no key asks the credential service for the running job's key
    when its caller still holds it runnable, and for none otherwise."""
    admission = _admission(monkeypatch)
    held = uuid4()
    if isinstance(read, Exception):
        admission.read.side_effect = read
    else:
        admission.read.return_value = _credential(credential_id=held, **read)
    active, job = _running([held], submitted_by=submitter)
    scene = _scene(active=active, jobs=(job,))

    with pytest.raises(TrialAnalysisRefused, match="different credential"):
        await _enqueue(scene, agent="goose")

    ask = admission.select.await_args.kwargs
    assert ask["agent_credential_id"] == (held if asked else None)
    assert admission.read.await_count == (0 if submitter != USER else 1)


async def test_a_running_key_analysis_is_returned_when_the_same_key_is_chosen(
    monkeypatch,
) -> None:
    """When the credential service picks the key the running job holds, that analysis
    is the answer."""
    admission = _admission(monkeypatch)
    active, job = _running([admission.key.credential_id])
    scene = _scene(active=active, jobs=(job,))

    assert await _enqueue(scene, agent="goose") is active


async def test_a_model_must_be_known_to_queue(monkeypatch) -> None:
    """A launch is refused with the model-unknown code when no model is asked for,
    recorded on the trial or kept by an earlier analysis."""
    _admission(monkeypatch)
    scene = _scene(resolved_model_name=None, model_name=None)

    with pytest.raises(TrialAnalysisRefused, match="Choose a model") as refused:
        await _enqueue(scene)

    assert refused.value.code == BLOCKED_MODEL_UNKNOWN
    assert scene.events == []


@pytest.mark.parametrize(
    ("asked", "agent", "model"),
    [
        pytest.param({}, "claude-code", "kept/model", id="kept"),
        pytest.param(
            {"agent": "goose", "model": "asked/model"},
            "goose",
            "asked/model",
            id="asked",
        ),
    ],
)
async def test_the_callers_previous_analysis_fills_what_is_not_asked(
    monkeypatch, asked, agent, model
) -> None:
    """An agent or model the launch leaves out comes from the caller's last analysis
    of the trial, and one it names wins."""
    admission = _admission(monkeypatch)
    previous = _analysis(agent="claude-code", model="kept/model")
    scene = _scene(previous=previous, jobs=(_job(job_id=previous.job_id),))

    queued = await _enqueue(scene, **asked)

    assert (queued.agent, queued.model) == (agent, model)
    assert admission.estimate.call_args.kwargs["agents"] == [agent]
    assert admission.estimate.call_args.kwargs["models"] == [model]


async def test_the_previous_analysis_is_read_for_this_trial_and_this_caller(
    monkeypatch,
) -> None:
    """The caller's previous analysis is read by this trial's id and the caller's id, so
    another user's analysis never sets the inherited target."""
    _admission(monkeypatch)
    previous = _analysis(agent="claude-code", model="kept/model")
    scene = _scene(previous=previous, jobs=(_job(job_id=previous.job_id),))

    await _enqueue(scene)

    bound = _bound(scene.session.scalar.await_args_list[1])
    assert scene.trial.trial_id in bound
    assert USER in bound


@pytest.mark.parametrize(
    ("asked", "tokens", "rate"),
    [
        pytest.param({}, 100_000, 15.0, id="defaults"),
        pytest.param(
            {
                "estimated_tokens_per_trial": 50_000,
                "blended_usd_per_million_tokens": 9.0,
            },
            50_000,
            9.0,
            id="named",
        ),
    ],
)
async def test_the_spend_is_estimated_for_one_attempt_and_stored(
    monkeypatch, asked, tokens, rate
) -> None:
    """The estimate prices one attempt of the agent and model at the launch's token
    figures, and the job row keeps it."""
    admission = _admission(monkeypatch)
    scene = _scene()

    await _enqueue(scene, **asked)

    admission.estimate.assert_called_once_with(
        agents=["goose"],
        models=[MODEL],
        n_attempts=1,
        tokens_per_trial=tokens,
        usd_per_million_tokens=rate,
    )
    assert _job_row(scene).estimated_usd == ESTIMATE


@pytest.mark.parametrize(
    "make_scene",
    [
        pytest.param(_scene, id="no-gateway"),
        pytest.param(lambda: _gateway_scene(credential_id=uuid4()), id="byok"),
        pytest.param(lambda: _gateway_scene(), id="platform"),
    ],
)
async def test_a_meter_checks_the_estimate_and_a_refusal_queues_nothing(
    monkeypatch, make_scene
) -> None:
    """On every route the spend ceiling is checked on the estimate before the route is
    admitted or any row is added, and its refusal reaches the caller."""
    admission = _admission(monkeypatch)
    meter = object()
    admission.ceiling.side_effect = SpendRefused(
        CeilingDecision(allowed=False, estimated_usd=ESTIMATE, reason="over budget")
    )
    scene = make_scene()

    with pytest.raises(SpendRefused, match="over budget"):
        await _enqueue(
            scene,
            meter=meter,
            gateway_lifecycle=object(),
            registry=_registry(_proof()),
            catalogs=object(),
        )

    admission.ceiling.assert_awaited_once_with(
        meter, user_id=USER, estimated_usd=ESTIMATE
    )
    admission.byok.assert_not_called()
    admission.retry.assert_not_called()
    assert scene.events == []


async def test_an_analysis_cannot_be_queued_without_a_meter(monkeypatch) -> None:
    """A call without a meter is a TypeError, so no analysis is queued unmetered."""
    admission = _admission(monkeypatch)
    scene = _scene()

    with pytest.raises(TypeError, match="meter"):
        await enqueue_trial_analysis(  # type: ignore[call-arg]
            cast(AsyncSession, scene.session),
            scene.trial,
            agent=None,
            model=None,
            credential_id=None,
            submitted_by=USER,
            environment="gcpbatch",
        )

    admission.ceiling.assert_not_called()
    assert scene.events == []


def _gateway_scene(**route_fields: Any) -> SimpleNamespace:
    """A trial whose source job ran on a gateway route, *route_fields* overriding."""
    return _scene(source_fields={"gateway_route": _route(**route_fields)})


async def test_a_gateway_analysis_keeps_the_retained_model(monkeypatch) -> None:
    """A source on a gateway route cannot be analyzed with another model."""
    _admission(monkeypatch)
    scene = _gateway_scene(credential_id=uuid4())

    with pytest.raises(TrialAnalysisRefused, match="retained model"):
        await _enqueue(
            scene,
            model="other/model",
            gateway_lifecycle=object(),
            registry=_registry(_proof()),
        )


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param({"gateway_lifecycle": None}, id="no-lifecycle"),
        pytest.param({"registry": None}, id="no-registry"),
    ],
)
async def test_a_gateway_analysis_needs_the_gateway_and_its_registry(
    monkeypatch, missing
) -> None:
    """Without the gateway lifecycle or the harness registry, a gateway source is
    refused as an unsupported route."""
    _admission(monkeypatch)
    scene = _gateway_scene(credential_id=uuid4())
    given = {"gateway_lifecycle": object(), "registry": _registry(_proof())}

    with pytest.raises(TrialAnalysisRefused) as refused:
        await _enqueue(scene, **{**given, **missing})

    assert refused.value.code == BLOCKED_UNSUPPORTED_ROUTE
    assert scene.events == []


async def test_a_byok_route_needs_the_model_catalog(monkeypatch) -> None:
    """A BYOK source is refused when no model catalog is wired."""
    _admission(monkeypatch)
    scene = _gateway_scene(credential_id=uuid4())

    with pytest.raises(TrialAnalysisRefused, match="catalog is unavailable"):
        await _enqueue(
            scene,
            gateway_lifecycle=object(),
            registry=_registry(_proof()),
            catalogs=None,
        )


async def test_a_byok_credential_that_cannot_serve_the_model_is_refused(
    monkeypatch,
) -> None:
    """An admission with no intent for the model refuses the launch."""
    admission = _admission(monkeypatch)
    admission.byok.return_value = None
    scene = _gateway_scene(credential_id=uuid4())

    with pytest.raises(TrialAnalysisRefused, match="cannot serve this model"):
        await _enqueue(
            scene,
            gateway_lifecycle=object(),
            registry=_registry(_proof()),
            catalogs=object(),
        )


@pytest.mark.parametrize("asked_key", [True, False])
async def test_a_byok_analysis_is_admitted_on_the_named_or_stored_key(
    monkeypatch, asked_key
) -> None:
    """A BYOK source is admitted on the named key, else the route's own; the intent's
    route, channel and model become the job's, with no key bound beside the route."""
    admission = _admission(monkeypatch)
    stored, named = uuid4(), uuid4()
    route = _route(credential_id=stored, provider=CredentialProvider.ANTHROPIC)
    scene = _scene(source_fields={"gateway_route": route})
    lifecycle, registry, catalogs = object(), _registry(_proof()), object()
    intent = admission.byok.return_value

    await _enqueue(
        scene,
        credential_id=named if asked_key else None,
        gateway_lifecycle=lifecycle,
        registry=registry,
        catalogs=catalogs,
    )

    job = _job_row(scene)
    ask = admission.byok.await_args
    assert ask.args[1:4] == (lifecycle, registry, catalogs)
    assert ask.kwargs == {
        "job_id": job.job_id,
        "submitted_by": USER,
        "credential_id": named if asked_key else stored,
        "targets": (),
        "agents": ["goose"],
        "models": [route.model],
        "self_hosted": {},
        "judge_selector": None,
        "judge_credential_id": None,
    }
    intent.route_row.assert_called_once_with(job_id=job.job_id)
    assert job.gateway_route is intent.route_row.return_value
    assert job.credentials == []
    assert job.harbor_job_config["gateway_channel"] == {"channel": "byok"}
    assert job.harbor_job_config["agents"] == [
        {"name": "goose", "model_name": "harbor/byok"}
    ]


@pytest.mark.parametrize(
    "refusal",
    [
        JobSubmissionRefused("no task"),
        ValueError("bad shape"),
        CredentialForbidden("not yours"),
        CredentialNotFound("gone"),
    ],
    ids=["refused", "value-error", "forbidden", "not-found"],
)
@pytest.mark.parametrize("funding", ["byok", "platform"])
async def test_a_route_admission_failure_is_an_unsupported_route(
    monkeypatch, refusal, funding
) -> None:
    """Each way admitting the gateway route can fail is refused as an unsupported
    route with the failure's own message."""
    admission = _admission(monkeypatch)
    admission.byok.side_effect = refusal
    admission.retry.side_effect = refusal
    scene = _gateway_scene(credential_id=uuid4() if funding == "byok" else None)

    with pytest.raises(TrialAnalysisRefused, match=str(refusal)) as refused:
        await _enqueue(
            scene,
            gateway_lifecycle=object(),
            registry=_registry(_proof()),
            catalogs=object(),
        )

    assert refused.value.code == BLOCKED_UNSUPPORTED_ROUTE
    assert scene.events == []


@pytest.mark.parametrize(
    ("model", "plan"),
    [
        pytest.param("openai/gpt-x", "platform_litellm_plan", id="platform-model"),
        pytest.param(
            "self-hosted/llama-7b", "self_hosted_plan", id="self-hosted-model"
        ),
    ],
)
async def test_a_platform_route_is_retried_and_proved_by_its_model_kind(
    monkeypatch, model, plan
) -> None:
    """A platform route is re-admitted with owner-key spend allowed and proved by the
    self-hosted plan for a self-hosted model, else the platform plan."""
    admission = _admission(monkeypatch)
    fresh = _route(protocol=PROTOCOL, model=model)
    admission.retry.return_value = fresh
    proof = _proof()
    registry = _registry(proof)
    scene = _gateway_scene()
    lifecycle = object()

    await _enqueue(
        scene,
        gateway_lifecycle=lifecycle,
        registry=registry,
        may_spend_owner_keys=True,
    )

    job = _job_row(scene)
    ask = admission.retry.await_args
    assert ask.args[1:4] == (scene.source.gateway_route, lifecycle, job.job_id)
    assert ask.kwargs == {
        "user_id": USER,
        "credential_override": False,
        "may_spend_owner_keys": True,
        "agent_only": True,
    }
    used, unused = (
        (registry.platform_litellm_plan, registry.self_hosted_plan)
        if plan == "platform_litellm_plan"
        else (registry.self_hosted_plan, registry.platform_litellm_plan)
    )
    unused.assert_not_called()
    used.assert_called_once()
    assert used.call_args.args[:2] == (("goose",), model)
    assert job.gateway_route is fresh
    assert job.credentials == []
    assert job.harbor_job_config["gateway_channel"] == {"channel": "platform"}
    assert job.harbor_job_config["agents"] == [
        {"name": "goose", "model_name": "harbor/platform"}
    ]
    admission.readmit.assert_not_called()


async def test_a_key_named_for_a_platform_route_reaches_the_helper_as_an_override(
    monkeypatch,
) -> None:
    """A launch naming a key asks the retry helper for an override; the helper's refusal
    reaches the caller as an unsupported route, with nothing queued."""
    admission = _admission(monkeypatch)
    refusal = JobSubmissionRefused("a gateway run keeps its original funding route")
    admission.retry.side_effect = refusal
    scene = _gateway_scene()

    with pytest.raises(TrialAnalysisRefused, match=str(refusal)) as refused:
        await _enqueue(
            scene,
            credential_id=uuid4(),
            gateway_lifecycle=object(),
            registry=_registry(_proof()),
        )

    assert refused.value.code == BLOCKED_UNSUPPORTED_ROUTE
    assert admission.retry.await_args.kwargs["credential_override"] is True
    assert scene.events == []


async def test_a_platform_route_whose_protocol_differs_is_readmitted(
    monkeypatch,
) -> None:
    """A route admitted under another protocol than the proved one takes the proved
    protocol and is admitted again."""
    admission = _admission(monkeypatch)
    fresh = _route(protocol="anthropic_compatible", model="openai/gpt-x")
    admission.retry.return_value = fresh
    scene = _gateway_scene()

    await _enqueue(
        scene, gateway_lifecycle=object(), registry=_registry(_proof(PROTOCOL))
    )

    assert fresh.protocol == PROTOCOL
    admission.readmit.assert_awaited_once_with(
        scene.session, fresh, user_id=USER, agent_only=True
    )


@pytest.mark.parametrize(
    ("agent", "key_asked"),
    [
        pytest.param(None, True, id="same-agent"),
        pytest.param("claude-code", False, id="other-agent"),
    ],
)
async def test_the_key_of_the_retained_job_is_offered_only_to_its_own_agent(
    monkeypatch, agent, key_asked
) -> None:
    """The earlier analysis's key is the credential service's starting point only for
    the agent that analysis ran."""
    admission = _admission(monkeypatch)
    held = uuid4()
    previous = _analysis(agent="goose", model=MODEL)
    earlier = _job(
        job_id=previous.job_id,
        credentials=[
            JobCredential(
                job_id=previous.job_id, role=CredentialRole.AGENT, credential_id=held
            )
        ],
    )
    scene = _scene(previous=previous, jobs=(earlier,), agent_name="claude-code")

    await _enqueue(scene, agent=agent)

    ask = admission.select.await_args.kwargs
    assert ask["agent_credential_id"] == (held if key_asked else None)


async def test_a_key_analysis_binds_the_chosen_credential(monkeypatch) -> None:
    """With no gateway route, the credential the service picks is bound to the job as
    its agent key."""
    admission = _admission(monkeypatch)
    scene = _scene()

    await _enqueue(scene)

    job = _job_row(scene)
    assert [(c.role, c.credential_id) for c in job.credentials] == [
        (CredentialRole.AGENT, admission.key.credential_id)
    ]
    assert job.gateway_route is None
    assert "gateway_channel" not in job.harbor_job_config


async def test_the_nop_agent_is_queued_without_a_key(monkeypatch) -> None:
    """A `nop` analysis asks for no credential and binds none."""
    admission = _admission(monkeypatch)
    scene = _scene()

    await _enqueue(scene, agent="nop")

    admission.select.assert_not_called()
    assert _job_row(scene).credentials == []


@pytest.mark.parametrize(
    ("trial_fields", "config", "owner_only"),
    [
        pytest.param({"owner_only": True}, {}, True, id="private-trial"),
        pytest.param({}, {"owner_only": True}, True, id="private-source"),
        pytest.param({}, {}, None, id="public"),
    ],
)
async def test_a_private_trial_or_source_marks_the_job_owner_only(
    monkeypatch, trial_fields, config, owner_only
) -> None:
    """The analysis job is owner-only when its trial or its source job is private."""
    _admission(monkeypatch)
    scene = _scene(
        source_fields={"harbor_job_config": {"jobs": [], **config}}, **trial_fields
    )

    await _enqueue(scene)

    assert _job_row(scene).harbor_job_config.get("owner_only") is owner_only


async def test_a_private_earlier_analysis_marks_the_job_owner_only(monkeypatch) -> None:
    """Privacy follows the job the new analysis inherits from, not only the source."""
    _admission(monkeypatch)
    previous = _analysis(agent="goose", model=MODEL)
    earlier = _job(
        job_id=previous.job_id, harbor_job_config={"jobs": [], "owner_only": True}
    )
    scene = _scene(previous=previous, jobs=(earlier,))

    await _enqueue(scene)

    assert _job_row(scene).harbor_job_config["owner_only"] is True


async def test_the_job_row_is_added_and_flushed_before_its_analysis(
    monkeypatch,
) -> None:
    """The pending job is written first, so the analysis row's key to it holds, and
    both carry what the launch chose."""
    _admission(monkeypatch)
    scene = _scene()

    queued = await _enqueue(scene, environment="docker")

    job, first_flush, added, last_flush = scene.events
    assert (first_flush, last_flush) == ("flush", "flush")
    assert added is queued
    assert (job.kind, job.submitted_by, job.status) == (
        TRIAL_ANALYZE_KIND,
        USER,
        RunStatus.PENDING,
    )
    assert (job.environment, job.max_attempts) == ("docker", 3)
    assert (queued.job_id, queued.source_trial_id) == (
        job.job_id,
        scene.trial.trial_id,
    )
    assert (queued.agent, queued.model) == ("goose", MODEL)
    assert job.harbor_job_config == {
        "n_attempts": 1,
        "agents": [{"name": "goose", "model_name": MODEL}],
        "tasks": [{"path": f"local:analysis-{job.job_id}"}],
    }


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        pytest.param(
            CredentialSelectionAmbiguous("two keys"),
            BLOCKED_CREDENTIAL_AMBIGUOUS,
            id="ambiguous",
        ),
        pytest.param(CredentialNotFound("gone"), BLOCKED_NO_CREDENTIAL, id="not-found"),
        pytest.param(CredentialForbidden("no"), BLOCKED_NO_CREDENTIAL, id="forbidden"),
        pytest.param(
            CredentialUnusable("revoked"), BLOCKED_UNSUPPORTED_ROUTE, id="unusable"
        ),
        pytest.param(
            CredentialRolesConflict("roles"), BLOCKED_UNSUPPORTED_ROUTE, id="roles"
        ),
    ],
)
async def test_a_credential_the_service_cannot_choose_is_refused_by_kind(
    monkeypatch, failure, code
) -> None:
    """Each way the credential service can fail maps to its own blocked code, with the
    service's message, and nothing is queued."""
    admission = _admission(monkeypatch)
    admission.select.side_effect = failure
    scene = _scene()

    with pytest.raises(TrialAnalysisRefused, match=str(failure)) as refused:
        await _enqueue(scene)

    assert refused.value.code == code
    assert scene.events == []


@pytest.mark.parametrize(
    ("named", "expected"),
    [
        pytest.param({"revoked_at": STARTED}, BLOCKED_CREDENTIAL_EXPIRED, id="revoked"),
        pytest.param({}, BLOCKED_UNSUPPORTED_ROUTE, id="healthy"),
        pytest.param(CredentialNotFound("gone"), BLOCKED_UNSUPPORTED_ROUTE, id="gone"),
        pytest.param(
            CredentialForbidden("no"), BLOCKED_UNSUPPORTED_ROUTE, id="not-theirs"
        ),
    ],
)
async def test_an_unusable_named_key_is_expired_only_when_its_health_says_so(
    monkeypatch, named, expected
) -> None:
    """When the service calls a named key unusable, the code is `credential_expired`
    only if that key is stored and unhealthy, else an unsupported route."""
    admission = _admission(monkeypatch)
    admission.select.side_effect = CredentialUnusable("unusable")
    if isinstance(named, Exception):
        admission.read.side_effect = named
    else:
        admission.read.return_value = _credential(**named)
    key = uuid4()
    scene = _scene()

    with pytest.raises(TrialAnalysisRefused) as refused:
        await _enqueue(scene, credential_id=key)

    assert refused.value.code == expected
    assert admission.read.await_args.kwargs == {"credential_id": key, "user_id": USER}


async def test_a_choice_with_no_agent_key_is_refused(monkeypatch) -> None:
    """A service answer that holds no agent credential is refused as no credential."""
    admission = _admission(monkeypatch)
    admission.select.return_value = {}
    scene = _scene()

    with pytest.raises(TrialAnalysisRefused, match="one exact runnable") as refused:
        await _enqueue(scene)

    assert refused.value.code == BLOCKED_NO_CREDENTIAL
    assert scene.events == []
