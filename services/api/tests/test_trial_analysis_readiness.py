"""Trial analysis readiness and the refusals and bundle reuse of its prepare step,
with the session, credential service and artifact reads mocked."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, call
from uuid import uuid4

import pytest
import sqlalchemy as sa
from attempt_outcome_backfill_support import _resolved, _trial
from session_reads_support import _db
from sqlalchemy.ext.asyncio import AsyncSession
from trial_analysis_support import (
    STARTED,
    USER,
    _analysis,
    _credential,
    _job,
    _route,
)

from ge_api.db.tables import JobCredential, JobSubmission, Trial, TrialAnalysis
from ge_api.services import jobs, trial_analysis
from ge_api.services.credentials import CredentialUnusable
from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL
from ge_api.services.trial_analysis import (
    BLOCKED_ARTIFACT_UNAVAILABLE,
    BLOCKED_CREDENTIAL_EXPIRED,
    BLOCKED_MODEL_UNKNOWN,
    BLOCKED_NO_CREDENTIAL,
    BLOCKED_UNSUPPORTED_ROUTE,
    AnalysisReadiness,
    TrialAnalysisRefused,
    prepare_trial_analysis,
    trial_analysis_readiness,
)
from ge_core.lanes import REMOTE_PHASE_LANES
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)

MODEL = "openrouter/x:free"
DIGEST = "sha256:" + "ab" * 32
FINISHED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
LONG_PAST = datetime(2026, 1, 1, tzinfo=UTC)
ROOT = Path("/bundles")
REMOTE = sorted(REMOTE_PHASE_LANES)[0]
ARTIFACTS_GONE = "source trial artifacts are unavailable"
NEEDS_ONE = "analysis requires one exact runnable credential; register"
ANTHROPIC_KEYS = (CredentialProvider.ANTHROPIC, frozenset({CredentialKind.API_KEY}))


def _source(**fields: Any) -> JobSubmission:
    """A retained source job with outputs and no gateway route, *fields* overriding."""
    return _job(**{"output_dir": "cas:abc", **fields})


def _trial_of(source: JobSubmission, **fields: Any) -> Trial:
    """A finished goose trial of *source* on the free model, *fields* overriding."""
    trial = _trial(job_id=source.job_id)
    trial.finished_at = FINISHED_AT
    for name, value in fields.items():
        setattr(trial, name, value)
    return trial


def _expected(**fields: Any) -> AnalysisReadiness:
    """Readiness of a retained goose trial on the free model, *fields* overriding."""
    return AnalysisReadiness(
        **{
            "artifact_available": True,
            "agent": "goose",
            "model": MODEL,
            "credential_required": True,
            "runnable": False,
            "blocked_code": None,
            "blocked_reason": None,
            **fields,
        }
    )


def _reads(source: JobSubmission) -> Any:
    """A session that finds *source* and no earlier analysis by the caller."""
    return _db(
        get={JobSubmission: {source.job_id: source}},
        scalar={"trial_analyses": None},
    )


async def _readiness(session: Any, trial: Trial, **kwargs: Any) -> AnalysisReadiness:
    """What readiness tells USER about *trial*, *kwargs* overriding the call."""
    return await trial_analysis_readiness(
        cast(AsyncSession, session), trial, user_id=USER, **kwargs
    )


def _listing(monkeypatch: pytest.MonkeyPatch, found: list[Any]) -> AsyncMock:
    """Replace the credential listing with one that returns *found*."""
    listing = AsyncMock(return_value=found)
    monkeypatch.setattr(trial_analysis, "list_credentials", listing)
    return listing


def _candidates(
    monkeypatch: pytest.MonkeyPatch,
    requirement: Any,
    found: list[Any] | None = None,
    *,
    raises: Exception | None = None,
) -> AsyncMock:
    """Replace the agent credential lookup with one that returns *requirement* and
    *found*, or raises *raises*."""
    lookup = AsyncMock(return_value=(requirement, found or []), side_effect=raises)
    monkeypatch.setattr(trial_analysis, "candidate_credentials_for_agent", lookup)
    return lookup


@pytest.mark.parametrize(
    ("trial_fields", "job_fields"),
    [
        pytest.param({"job_id": None}, {}, id="no-source-job"),
        pytest.param({"finished_at": None}, {}, id="unfinished"),
        pytest.param({}, {"output_dir": None}, id="no-outputs"),
        pytest.param({}, {"purged_at": FINISHED_AT}, id="purged"),
    ],
)
async def test_unretained_outputs_block_analysis(trial_fields, job_fields) -> None:
    """A trial with no source job, no finish, or a source whose outputs are gone is
    blocked as artifact-unavailable."""
    source = _source(**job_fields)
    trial = _trial_of(source, **trial_fields)

    readiness = await _readiness(_reads(source), trial)

    assert readiness == _expected(
        artifact_available=False,
        blocked_code=BLOCKED_ARTIFACT_UNAVAILABLE,
        blocked_reason="the retained trial trajectory is unavailable",
    )


@pytest.mark.parametrize(
    ("agent", "resolved", "requested", "model", "needs_key"),
    [
        pytest.param(
            "goose", "openrouter/x:r", MODEL, "openrouter/x:r", True, id="resolved"
        ),
        pytest.param("goose", None, MODEL, MODEL, True, id="requested"),
        pytest.param("goose", None, None, "", True, id="unnamed"),
        pytest.param("nop", None, MODEL, MODEL, False, id="nop"),
        pytest.param("oracle", None, MODEL, MODEL, True, id="oracle"),
    ],
)
async def test_a_blocked_trial_names_its_model_and_key_need(
    agent, resolved, requested, model, needs_key
) -> None:
    """The trial's resolved model beats its requested one, and only `nop` needs no
    key."""
    source = _source()
    trial = _trial_of(
        source,
        agent_name=agent,
        resolved_model_name=resolved,
        model_name=requested,
        finished_at=None,
    )

    readiness = await _readiness(_reads(source), trial)

    assert readiness == _expected(
        artifact_available=False,
        agent=agent,
        model=model,
        credential_required=needs_key,
        blocked_code=BLOCKED_ARTIFACT_UNAVAILABLE,
        blocked_reason="the retained trial trajectory is unavailable",
    )


@pytest.mark.parametrize(
    ("agent", "needs_key"),
    [("goose", True), ("nop", False), ("oracle", True)],
)
async def test_a_trial_with_no_recorded_model_is_blocked(agent, needs_key) -> None:
    """With no resolved or requested model, analysis cannot name one to launch."""
    source = _source()
    trial = _trial_of(source, agent_name=agent, model_name=None)

    readiness = await _readiness(_reads(source), trial)

    assert readiness == _expected(
        agent=agent,
        model="",
        credential_required=needs_key,
        blocked_code=BLOCKED_MODEL_UNKNOWN,
        blocked_reason=(
            "the retained trial has no recorded model; analysis cannot "
            "name an exact model to launch"
        ),
    )


@pytest.mark.parametrize(
    ("trial_fields", "blocked"),
    [
        pytest.param(
            {"finished_at": None},
            {
                "artifact_available": False,
                "blocked_code": BLOCKED_ARTIFACT_UNAVAILABLE,
                "blocked_reason": "the retained trial trajectory is unavailable",
            },
            id="unfinished",
        ),
        pytest.param(
            {"model_name": None},
            {
                "model": "",
                "blocked_code": BLOCKED_MODEL_UNKNOWN,
                "blocked_reason": (
                    "the retained trial has no recorded model; analysis cannot "
                    "name an exact model to launch"
                ),
            },
            id="no-model",
        ),
    ],
)
# Review (nop with a BYOK route): no such trial exists. Route planning refuses nop
# (credentialless, gateway_protocol unproven), so no nop job holds a route, and
# readiness takes no agent override; the nop test below covers the no-route case.
@pytest.mark.parametrize(
    ("route_fields", "needs_key"),
    [
        pytest.param(None, True, id="no-route"),
        pytest.param({}, False, id="platform-route"),
        pytest.param({"credential_id": uuid4()}, True, id="byok-route"),
    ],
)
async def test_a_blocked_trial_needs_a_key_only_where_enqueue_would(
    trial_fields, blocked, route_fields, needs_key
) -> None:
    """A blocked trial reports the key need `enqueue_trial_analysis` enforces: none
    on a platform route, one on a BYOK or no route."""
    route = None if route_fields is None else _route(**route_fields)
    source = _source(gateway_route=route)
    trial = _trial_of(source, **trial_fields)

    readiness = await _readiness(_reads(source), trial)

    assert readiness == _expected(credential_required=needs_key, **blocked)


async def test_the_nop_agent_is_runnable_without_a_credential() -> None:
    """A `nop` trial needs no credential and no route, so it can always be run."""
    source = _source()
    trial = _trial_of(source, agent_name="nop")

    readiness = await _readiness(_reads(source), trial)

    assert readiness == _expected(agent="nop", credential_required=False, runnable=True)


async def test_readiness_and_launch_share_one_zero_cost_agent_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving an agent into the zero-cost registry frees both readiness and launch
    of a stored credential, so neither keeps its own copy of the `nop` rule."""
    monkeypatch.setattr(jobs, "ZERO_COST_NATIVE_AGENTS", frozenset({"goose"}))
    source = _source()
    trial = _trial_of(source)

    readiness = await _readiness(_reads(source), trial)
    resolved = await trial_analysis._resolve_analysis_credential(
        cast(AsyncSession, _reads(source)),
        agent="goose",
        trial=trial,
        source_job=source,
        credential_id=None,
        submitted_by=USER,
    )

    assert readiness == _expected(credential_required=False, runnable=True)
    assert resolved is None


async def test_readiness_follows_the_previous_analysis_to_its_route() -> None:
    """The caller's last analysis fixes the agent and model, and its job's route
    decides the funding, not the source job's."""
    previous = _analysis(agent="claude-code", model="claude-sonnet-5-5")
    earlier = _job(job_id=previous.job_id, gateway_route=_route())
    source = _source()
    session = _db(
        get={JobSubmission: {source.job_id: source, previous.job_id: earlier}},
        scalar={"trial_analyses": previous},
    )

    readiness = await _readiness(session, _trial_of(source), may_spend_owner_keys=True)

    assert readiness == _expected(
        agent="claude-code",
        model="claude-sonnet-5-5",
        credential_required=False,
        runnable=True,
    )


@pytest.mark.parametrize("own_key", [True, False], ids=["byok", "platform"])
async def test_an_unavailable_gateway_blocks_either_funding(own_key) -> None:
    """A gateway route cannot run while the gateway is down, whoever pays."""
    route = _route(credential_id=uuid4() if own_key else None)
    source = _source(gateway_route=route)

    readiness = await _readiness(
        _reads(source), _trial_of(source), gateway_available=False
    )

    assert readiness == _expected(
        credential_required=own_key,
        blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
        blocked_reason="The model gateway is unavailable.",
    )


@pytest.mark.parametrize(
    ("alias", "may_spend", "refused"),
    [
        pytest.param(None, False, True, id="owner-keys-refused"),
        pytest.param(None, True, False, id="owner-keys-authorized"),
        pytest.param("sh-0123abcd-qwen-7b", False, False, id="self-hosted"),
    ],
)
async def test_a_platform_route_spends_owner_keys_only_when_allowed(
    alias, may_spend, refused
) -> None:
    """A route on the owner's keys needs the caller's authorization, and a
    self-hosted entry spends no owner key."""
    source = _source(gateway_route=_route(deployment_alias=alias))

    readiness = await _readiness(
        _reads(source), _trial_of(source), may_spend_owner_keys=may_spend
    )

    assert readiness == (
        _expected(
            credential_required=False,
            blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
            blocked_reason=OWNER_KEYS_SPEND_REFUSAL,
        )
        if refused
        else _expected(credential_required=False, runnable=True)
    )


async def test_a_byok_route_offers_the_providers_runnable_api_keys(
    monkeypatch,
) -> None:
    """Only the route provider's runnable API keys are offered, and the key the
    route kept is preselected over the others."""
    first, kept = _credential(label="first"), _credential(label="kept")
    skipped = [
        _credential(label="revoked", revoked_at=STARTED),
        _credential(label="other", provider=CredentialProvider.OPENAI),
        _credential(label="login", kind=CredentialKind.OAUTH_SUBSCRIPTION),
    ]
    listing = _listing(monkeypatch, [skipped[0], first, skipped[1], kept, skipped[2]])
    route = _route(
        provider=CredentialProvider.ANTHROPIC, credential_id=kept.credential_id
    )
    source = _source(gateway_route=route)
    session = _reads(source)

    readiness = await _readiness(session, _trial_of(source))

    assert readiness == _expected(
        credential_required=True,
        runnable=True,
        credential_options=[first, kept],
        preselected_credential_id=kept.credential_id,
    )
    listing.assert_awaited_once_with(session, user_id=USER, include_revoked=True)


async def test_a_byok_route_preselects_its_only_runnable_key(monkeypatch) -> None:
    """When the kept key is revoked, the one runnable key left is preselected."""
    kept = _credential(label="kept", revoked_at=STARTED)
    only = _credential(label="only")
    _listing(monkeypatch, [kept, only])
    route = _route(
        provider=CredentialProvider.ANTHROPIC, credential_id=kept.credential_id
    )
    source = _source(gateway_route=route)

    readiness = await _readiness(_reads(source), _trial_of(source))

    assert readiness == _expected(
        runnable=True,
        credential_options=[only],
        preselected_credential_id=only.credential_id,
    )


async def test_a_byok_route_with_several_keys_preselects_none(monkeypatch) -> None:
    """Several runnable keys, none of them the kept one, leave the choice open."""
    keys = [_credential(label="a"), _credential(label="b")]
    _listing(monkeypatch, keys)
    route = _route(provider=CredentialProvider.ANTHROPIC, credential_id=uuid4())
    source = _source(gateway_route=route)

    readiness = await _readiness(_reads(source), _trial_of(source))

    assert readiness == _expected(runnable=True, credential_options=keys)


async def test_a_byok_route_with_no_runnable_key_asks_for_one(monkeypatch) -> None:
    """No runnable key of the provider blocks the route and says to register one."""
    revoked = _credential(label="gone", revoked_at=STARTED)
    _listing(monkeypatch, [revoked, _credential(provider=CredentialProvider.OPENAI)])
    route = _route(
        provider=CredentialProvider.ANTHROPIC, credential_id=revoked.credential_id
    )
    source = _source(gateway_route=route)

    readiness = await _readiness(_reads(source), _trial_of(source))

    assert readiness == _expected(
        blocked_code=BLOCKED_NO_CREDENTIAL,
        blocked_reason="Register a runnable API key for this model's provider.",
    )


async def test_an_unusable_credential_lookup_blocks_the_route(monkeypatch) -> None:
    """An agent whose credentials cannot be looked up is blocked with the reason."""
    _candidates(monkeypatch, None, raises=CredentialUnusable("no verified mapping"))
    source = _source()

    readiness = await _readiness(_reads(source), _trial_of(source))

    assert readiness == _expected(
        blocked_code=BLOCKED_UNSUPPORTED_ROUTE, blocked_reason="no verified mapping"
    )


async def test_an_agent_no_credential_can_run_is_blocked(monkeypatch) -> None:
    """An agent with no credential requirement that is not spendless cannot run."""
    lookup = _candidates(monkeypatch, None)
    source = _source()
    session = _reads(source)

    readiness = await _readiness(session, _trial_of(source))

    assert readiness == _expected(
        blocked_code=BLOCKED_UNSUPPORTED_ROUTE,
        blocked_reason="no credential can run agent goose",
    )
    lookup.assert_awaited_once_with(
        session, user_id=USER, agent="goose", include_revoked=True
    )


async def test_a_spendless_agent_without_a_credential_asks_for_one(monkeypatch) -> None:
    """A spendless agent has no requirement to name, so the request is general."""
    # True matches enqueue, which needs a credential for every agent but `nop`.
    _candidates(monkeypatch, None)
    source = _source()

    readiness = await _readiness(_reads(source), _trial_of(source, agent_name="oracle"))

    assert readiness == _expected(
        agent="oracle",
        blocked_code=BLOCKED_NO_CREDENTIAL,
        blocked_reason=f"{NEEDS_ONE} a credential to continue",
    )


async def test_no_credential_of_the_required_provider_names_it(monkeypatch) -> None:
    """With none stored, the reason names the provider the agent needs."""
    _candidates(monkeypatch, ANTHROPIC_KEYS)
    source = _source()

    readiness = await _readiness(
        _reads(source), _trial_of(source, agent_name="claude-code")
    )

    # The start and end checks hold every word but the article, left out because the
    # code writes "a" before any provider name ("a anthropic").
    reason = readiness.blocked_reason or ""
    assert readiness == _expected(
        agent="claude-code", blocked_code=BLOCKED_NO_CREDENTIAL, blocked_reason=reason
    )
    assert reason.startswith(NEEDS_ONE)
    assert reason.endswith("anthropic credential to continue")


@pytest.mark.parametrize(
    ("newest", "code", "reason"),
    [
        pytest.param(
            {"expires_at": LONG_PAST},
            BLOCKED_CREDENTIAL_EXPIRED,
            "credential 'new' expired at",
            id="expired",
        ),
        pytest.param(
            {"revoked_at": STARTED},
            BLOCKED_CREDENTIAL_EXPIRED,
            "credential 'new' was revoked at",
            id="revoked",
        ),
        pytest.param(
            {"kind": CredentialKind.ADMIN_KEY},
            BLOCKED_NO_CREDENTIAL,
            "credential 'new' is an admin key",
            id="unsupported",
        ),
    ],
)
async def test_the_newest_unusable_credential_explains_the_block(
    monkeypatch, newest, code, reason
) -> None:
    """With nothing runnable, the newest credential's health picks the code and the
    reason, not the first or last one listed."""
    held = [
        _credential(label="old", revoked_at=STARTED, created_at=STARTED.replace(day=2)),
        _credential(label="new", created_at=STARTED.replace(day=3), **newest),
        _credential(
            label="oldest", revoked_at=STARTED, created_at=STARTED.replace(day=1)
        ),
    ]
    _candidates(monkeypatch, ANTHROPIC_KEYS, held)
    source = _source()

    readiness = await _readiness(
        _reads(source), _trial_of(source, agent_name="claude-code")
    )

    assert (readiness.blocked_code, readiness.runnable) == (code, False)
    assert (readiness.blocked_reason or "").startswith(reason)


@pytest.mark.parametrize(
    ("count", "bound", "chosen"),
    [
        pytest.param(2, "last", 1, id="source-key-among-two"),
        pytest.param(2, "stranger", None, id="source-key-not-offered"),
        pytest.param(2, None, None, id="two-keys-no-source-key"),
        pytest.param(1, "stranger", 0, id="one-key-source-key-not-offered"),
        pytest.param(1, "revoked", 0, id="one-key-source-key-revoked"),
        pytest.param(2, "revoked", None, id="two-keys-source-key-revoked"),
        pytest.param(1, None, 0, id="one-key"),
    ],
)
async def test_a_runnable_key_is_preselected_by_the_source_or_by_being_alone(
    monkeypatch, count, bound, chosen
) -> None:
    """Unusable keys are neither offered nor preselected; the source job's own key
    is preselected when offered, else the lone key, else none."""
    keys = [_credential(label=f"k{index}") for index in range(count)]
    gone = _credential(label="gone", revoked_at=STARTED)
    _candidates(monkeypatch, ANTHROPIC_KEYS, [gone, *keys])
    held = {
        None: None,
        "last": keys[-1].credential_id,
        "stranger": uuid4(),
        "revoked": gone.credential_id,
    }[bound]
    bindings = [
        JobCredential(job_id=uuid4(), role=CredentialRole.AGENT, credential_id=held)
    ]
    source = _source(credentials=bindings if held else [])

    readiness = await _readiness(
        _reads(source), _trial_of(source, agent_name="claude-code")
    )

    assert readiness == _expected(
        agent="claude-code",
        runnable=True,
        credential_options=keys,
        preselected_credential_id=None
        if chosen is None
        else keys[chosen].credential_id,
    )


async def test_a_spendless_agent_may_use_any_runnable_credential(monkeypatch) -> None:
    """A spendless agent names no provider, and any runnable credential is offered."""
    key = _credential(label="any")
    _candidates(monkeypatch, None, [key])
    source = _source()

    readiness = await _readiness(_reads(source), _trial_of(source, agent_name="oracle"))

    assert readiness == _expected(
        agent="oracle",
        runnable=True,
        credential_options=[key],
        preselected_credential_id=key.credential_id,
    )


def _rows(
    *,
    environment: str = "docker",
    digest: str | None = None,
    source_fields: dict[str, Any] | None = None,
    **trial_fields: Any,
) -> SimpleNamespace:
    """The analysis job, its analysis (with *digest* saved if given), the source
    trial and the source job."""
    source = _source(**(source_fields or {}))
    trial = _trial_of(source, **trial_fields)
    job = _job(environment=environment)
    analysis = _analysis(
        job_id=job.job_id, source_trial_id=trial.trial_id, bundle_digest=digest
    )
    return SimpleNamespace(job=job, analysis=analysis, trial=trial, source=source)


async def _prepare(
    rows: SimpleNamespace, *, lost: str | None = None, **kwargs: Any
) -> Path | None:
    """Prepare *rows*' analysis job, as if the stored row named *lost* is gone."""
    found = {
        "analysis": (TrialAnalysis, rows.job.job_id, rows.analysis),
        "trial": (Trial, rows.analysis.source_trial_id, rows.trial),
        "source": (JobSubmission, rows.source.job_id, rows.source),
    }
    session = _db(
        get={
            model: {} if name == lost else {key: row}
            for name, (model, key, row) in found.items()
        }
    )
    return await prepare_trial_analysis(
        cast(AsyncSession, session), rows.job, bundle_root=ROOT, **kwargs
    )


def _materialising(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the bundle download with a mock that records each ask."""
    materialise = AsyncMock()
    monkeypatch.setattr(trial_analysis, "materialise_bundle", materialise)
    return materialise


def _resolving(monkeypatch: pytest.MonkeyPatch, resolved: Any) -> AsyncMock:
    """Replace the source trial's tree resolve with one that returns *resolved*."""
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(trial_analysis, "resolve_job_trial", resolve)
    return resolve


def _reading(monkeypatch: pytest.MonkeyPatch, *, present: bool = True) -> list[str]:
    """Report the trial as *present* in its tree, and record each artifact name read."""
    asked: list[str] = []

    def read(_tree: Any, name: str) -> None:
        """Record the artifact name and find no file."""
        asked.append(name)

    monkeypatch.setattr(trial_analysis, "trial_present", lambda _tree: present)
    monkeypatch.setattr(trial_analysis, "read_artifact", read)
    return asked


@pytest.mark.parametrize(
    ("lost", "trial_fields", "source_fields", "message"),
    [
        pytest.param(
            "analysis", {}, {}, "lost its source association", id="no-analysis"
        ),
        pytest.param("trial", {}, {}, "source trial is unavailable", id="no-trial"),
        pytest.param(
            None, {"job_id": None}, {}, "source trial is unavailable", id="no-job"
        ),
        pytest.param("source", {}, {}, "source job is unavailable", id="no-source"),
        pytest.param(
            None, {}, {"output_dir": None}, "source job is unavailable", id="no-outputs"
        ),
    ],
)
async def test_a_launch_whose_rows_are_gone_is_refused(
    lost, trial_fields, source_fields, message
) -> None:
    """A missing analysis, trial or source job, or a source with no outputs, is
    refused before anything is read."""
    rows = _rows(source_fields=source_fields, **trial_fields)

    with pytest.raises(TrialAnalysisRefused, match=message):
        await _prepare(rows, lost=lost)


@pytest.mark.parametrize(
    ("trial_fields", "config", "owner_only"),
    [
        pytest.param({"owner_only": True}, {}, True, id="private-trial"),
        pytest.param({}, {"owner_only": True}, True, id="private-source"),
        pytest.param(
            {}, {"skill_overlay": {"owner_only": True}}, True, id="private-skill"
        ),
        pytest.param({}, {}, None, id="public"),
    ],
)
async def test_a_private_source_marks_the_analysis_owner_only(
    trial_fields, config, owner_only
) -> None:
    """The analysis job is owner-only when its trial or its source job is private."""
    rows = _rows(
        environment=REMOTE,
        digest=DIGEST,
        source_fields={"harbor_job_config": {"jobs": [], **config}},
        **trial_fields,
    )

    await _prepare(rows, storage=SimpleNamespace())

    assert rows.job.harbor_job_config.get("owner_only") is owner_only


@pytest.mark.parametrize(
    ("environment", "task_root"),
    [
        pytest.param("docker", None, id="local"),
        pytest.param("docker", Path("/launch"), id="local-launch-root"),
        pytest.param(REMOTE, None, id="remote"),
    ],
)
async def test_a_saved_bundle_is_reused_without_reading_the_source(
    monkeypatch, environment, task_root
) -> None:
    """A saved bundle becomes the task, is downloaded only for a local lane, and the
    source trial is never resolved."""
    rows = _rows(environment=environment, digest=DIGEST)
    materialise, resolve = _materialising(monkeypatch), _resolving(monkeypatch, None)
    storage = SimpleNamespace()
    local = environment not in REMOTE_PHASE_LANES

    wrapper = await _prepare(rows, storage=storage, task_bundle_root=task_root)

    assert wrapper == (ROOT / f"analysis-{rows.job.job_id}" if local else None)
    assert rows.job.harbor_job_config == {
        "jobs": [],
        "tasks": [{"path": f"cas:{DIGEST}"}],
    }
    assert materialise.await_args_list == (
        [call(storage, DIGEST, task_root or ROOT)] if local else []
    )
    resolve.assert_not_awaited()


@pytest.mark.parametrize(
    ("digest", "storage"),
    [
        pytest.param(DIGEST, None, id="bundle-without-storage"),
        pytest.param(None, SimpleNamespace(), id="storage-without-bundle"),
    ],
)
async def test_without_both_a_bundle_and_storage_the_source_is_resolved(
    monkeypatch, digest, storage
) -> None:
    """Only a saved bundle with storage skips the source; otherwise its tree is
    resolved with the launch's hooks, and a missing one refuses."""
    rows = _rows(digest=digest)
    resolve = _resolving(monkeypatch, None)
    lane_output, hook = object(), AsyncMock()

    with pytest.raises(TrialAnalysisRefused, match=ARTIFACTS_GONE):
        await _prepare(
            rows, storage=storage, lane_output_storage=lane_output, before_recovery=hook
        )

    resolve.assert_awaited_once_with(
        ANY,
        rows.source,
        trial_id=rows.trial.trial_id,
        trial_name=rows.trial.trial_name,
        agent_name="goose",
        storage=storage,
        lane_output_storage=lane_output,
        before_io=hook,
    )


async def test_a_trial_missing_from_its_tree_is_refused_and_the_tree_closed(
    monkeypatch,
) -> None:
    """A tree that does not hold the trial refuses and is still closed."""
    rows, resolved = _rows(), _resolved()
    _resolving(monkeypatch, resolved)
    asked = _reading(monkeypatch, present=False)

    with pytest.raises(TrialAnalysisRefused, match=ARTIFACTS_GONE):
        await _prepare(rows)

    cast(Any, resolved.reference).close.assert_awaited_once()
    assert asked == []


@pytest.mark.parametrize("lane", sorted(REMOTE_PHASE_LANES))
async def test_a_remote_analysis_needs_artifact_storage(monkeypatch, lane) -> None:
    """A remote lane with no storage refuses after reading the two source files, and
    the tree is closed."""
    rows, resolved = _rows(environment=lane), _resolved()
    _resolving(monkeypatch, resolved)
    asked = _reading(monkeypatch)

    with pytest.raises(TrialAnalysisRefused, match="requires artifact storage"):
        await _prepare(rows)

    assert asked == ["agent/trajectory.json", "verifier/reward-details.json"]
    cast(Any, resolved.reference).close.assert_awaited_once()


@pytest.mark.parametrize("build", [_job, _analysis, _credential, _route])
def test_each_fixture_sets_every_column_production_requires(build) -> None:
    """A fixture row carries a value for each non-null column that has no default."""
    row = build()

    unset = [
        column.key
        for column in sa.inspect(type(row)).columns
        if not column.nullable
        and column.default is None
        and column.server_default is None
        and not column.primary_key
        and getattr(row, column.key) is None
    ]

    assert unset == []
