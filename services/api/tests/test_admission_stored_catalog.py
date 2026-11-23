"""37: a launch admits against the stored public list while it is under a day old."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
import test_run_groups_drafts as draft_fixtures
from run_groups_api_support import (
    USER,
    _benchmark,
    _comparison,
    _group_count,
    _request,
    _versioned_codex_launch,
)
from test_gateway_catalog_reasoning import _intent
from test_jobs_api import (  # noqa: F401  (task is a fixture)
    ANTHROPIC_MODELS_BODY,
    _RecordingGatewayRouteLifecycle,
    _with_anthropic_byok,
    _with_gateway_registry,
    _with_meter,
    task,
)
from test_platform_catalogs import (  # noqa: F401  (wakes is a fixture)
    _ENDPOINT,
    _GATEWAY_ID,
    _catalog,
    _Gateway,
    _openai_service,
    _service,
    wakes,
)
from test_run_group_reruns import _finish, _launch
from test_run_groups_custom_source import OWNER, _custom_benchmark

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    Campaign,
    GatewayPlatformCatalog,
    JobGatewayRoute,
    JobSubmission,
    PlatformCatalog,
    RunGroup,
    UserCredential,
)
from ge_api.services import jobs as job_service
from ge_api.services.credentials import register_credential
from ge_api.services.jobs import (
    JobSubmissionRefused,
    ModelAdmission,
    _with_catalog_reasoning,
    validate_models_for_selected_credential,
)
from ge_api.services.platform_catalogs import (
    StoredPlatformCatalog,
    store_platform_catalog,
    stored_gateway_models,
    stored_platform_catalogs,
)
from ge_api.testing import as_user, statement_log, worker_sessions
from ge_core.adapters.cheaperinference_catalog import PRICE_MAX_AGE
from ge_core.adapters.model_catalogs import (
    GatewayCatalogSource,
    build_model_catalog_service,
    unavailable_catalog,
)
from ge_core.adapters.provider_http_catalogs import AnthropicModelsCatalog
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.model_providers import MODEL_PROVIDERS
from ge_core.ports.model_gateway import (
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
)
from ge_core.ports.runner import RunStatus

TIERED = "deepseek/deepseek-v4-flash"
_DOWN = unavailable_catalog(
    MODEL_PROVIDERS["openrouter"],
    "openrouter",
    CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
)


def _tiered(at: datetime) -> ModelCatalog:
    """OpenRouter's list at *at*: one model listing reasoning tiers, one without."""
    base = _catalog(at, TIERED, "acme/alpha")
    return replace(
        base,
        models=tuple(
            replace(model, efforts=("low", "medium", "high"))
            if model.provider_model_id == TIERED
            else model
            for model in base.models
        ),
    )


def _key() -> dict[CredentialRole, UserCredential]:
    """An OpenRouter key bound to the agent role, as a native launch selects it."""
    return {
        CredentialRole.AGENT: UserCredential(
            credential_id=uuid4(),
            user_id="user-openrouter",
            provider=CredentialProvider.OPENROUTER,
            kind=CredentialKind.API_KEY,
            secret_ref="file:openrouter",
        )
    }


async def _admit(session, service, model: str) -> dict[str, ModelCatalog]:
    """A native launch's membership check for one `openrouter/` model."""
    return await validate_models_for_selected_credential(
        session,
        models=[f"openrouter/{model}"],
        selected=_key(),
        catalogs=[],
        service=service,
    )


async def test_a_launch_admits_from_a_row_under_a_day_old_without_asking(
    session,
) -> None:
    """A fresh row admits its models with no live read, and a newer snapshot that drops
    a model refuses it from then on, still with no live read."""
    sessions = worker_sessions(session)
    await store_platform_catalog(
        session,
        "openrouter",
        _catalog(await database_now(session), "acme/alpha", "acme/retired"),
    )
    gateway = _Gateway()

    served = await _admit(session, _service(sessions, gateway), "acme/retired")
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "acme/alpha")
    )
    with pytest.raises(JobSubmissionRefused, match="acme/retired"):
        await _admit(session, _service(sessions, gateway), "acme/retired")

    assert {m.provider_model_id for m in served["openrouter"].models} == {
        "acme/alpha",
        "acme/retired",
    }
    assert gateway.asked == []


@pytest.mark.parametrize("row", ["missing", "expired"])
async def test_a_missing_or_expired_row_is_fetched_once_logged_and_rewritten(
    session,
    wakes,  # noqa: F811
    caplog,
    row,
) -> None:
    """Priming reads a missing or day-old row live once, logs the row's age, and stores
    the list, so the launch and the next one read the row; equal lists wake nobody."""
    sessions = worker_sessions(session)
    now = await database_now(session)
    if row == "expired":
        await store_platform_catalog(
            session, "openrouter", _catalog(now - PRICE_MAX_AGE, "acme/alpha")
        )
    gateway = _Gateway(_catalog(now, "acme/alpha"))
    service = _service(sessions, gateway)
    caplog.set_level(logging.ERROR, logger="ge_api.services.platform_catalogs")

    admission = await ModelAdmission().prime(session, service)
    await admission(
        session,
        models=["openrouter/acme/alpha"],
        selected=_key(),
        catalogs=[],
        service=service,
    )
    await _admit(session, service, "acme/alpha")

    assert len(gateway.asked) == 1
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert stored is not None and stored.observed_at > now
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    expected = (
        r"openrouter has no stored list"
        if row == "missing"
        else r"openrouter stored list is 1 day, 0:00:\d+\.\d+ old"
    )
    assert any(re.search(expected, line) for line in said), said
    assert wakes == (["platform_models"] if row == "missing" else [])


async def test_a_failed_fetch_on_an_expired_row_refuses_as_today_and_asks_once(
    session,
) -> None:
    """Past a day and with OpenRouter down, the launch keeps today's refusal; the row
    stands and the request asks OpenRouter once, not once per check."""
    sessions = worker_sessions(session)
    now = await database_now(session)
    await store_platform_catalog(
        session, "openrouter", _catalog(now - PRICE_MAX_AGE, "acme/alpha")
    )
    gateway = _Gateway(_DOWN)
    service = _service(sessions, gateway)

    admission = await ModelAdmission().prime(session, service)
    with pytest.raises(JobSubmissionRefused, match="openrouter catalog provider_un"):
        await admission(
            session,
            models=["openrouter/acme/alpha"],
            selected=_key(),
            catalogs=[],
            service=service,
        )

    assert len(gateway.asked) == 1
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert stored is not None and stored.observed_at == now - PRICE_MAX_AGE


@pytest.mark.parametrize("empty", [False, True], ids=["down", "empty"])
async def test_a_failed_fetch_keeps_the_expired_rows_reasoning_default(
    session, empty: bool
) -> None:
    """With the row a day old and OpenRouter down or listing nothing, a platform route
    still freezes the provider's default effort from the row at any age, asking once."""
    sessions = worker_sessions(session)
    now = await database_now(session)
    expired = _tiered(now - PRICE_MAX_AGE)
    expired = replace(
        expired,
        models=tuple(
            replace(model, default_effort="medium")
            if model.provider_model_id == TIERED
            else model
            for model in expired.models
        ),
    )
    await store_platform_catalog(session, "openrouter", expired)
    gateway = _Gateway(_catalog(now) if empty else _DOWN)
    service = _service(sessions, gateway)

    admission = await ModelAdmission().prime(session, service)
    frozen = await _with_catalog_reasoning(
        _intent(f"openrouter/{TIERED}"), service, session=session, admission=admission
    )

    assert frozen.model_supports_reasoning is True
    assert frozen.model_default_reasoning_effort == "medium"
    assert len(gateway.asked) == 1


async def test_a_platform_keyed_providers_stored_list_is_no_launch_snapshot(
    session,
) -> None:
    """Priming skips a direct provider's stored platform-key list, and a launch checks
    that provider live, as before, even with a fresh row stored."""
    sessions = worker_sessions(session)
    now = await database_now(session)
    await store_platform_catalog(session, "openrouter", _catalog(now, "acme/alpha"))
    await store_platform_catalog(
        session,
        "openai",
        replace(
            _catalog(now, "gpt-5.4"),
            provider=CredentialProvider.OPENAI,
            endpoint="https://api.openai.com/v1/models",
        ),
    )
    asked: list[str] = []
    service = _openai_service(sessions, asked, listed="gpt-5.5")

    admission = await ModelAdmission().prime(session, service)
    served = await admission.catalog(session, service, "openai")

    assert ([m.provider_model_id for m in served.models], len(asked)) == (
        ["gpt-5.5"],
        1,
    )


async def test_no_transaction_is_open_on_the_submit_session_during_the_fetch(
    session,
) -> None:
    """Priming ends the submit session's read before asking OpenRouter, so a slow answer
    holds no pooled connection."""
    sessions = worker_sessions(session)
    held: list[bool] = []

    async with sessions() as submit:

        class _Watching(_Gateway):
            """The live side, noting whether the submit session holds a transaction."""

            async def list_models(self, credential, freshness):
                """Note the submit session's state, then answer."""
                held.append(submit.in_transaction())
                return await super().list_models(credential, freshness)

        gateway = _Watching(_catalog(await database_now(session), "acme/alpha"))
        await ModelAdmission().prime(submit, _service(sessions, gateway))

    assert held == [False]


async def test_a_row_that_no_longer_validates_reads_as_no_row(session, caplog) -> None:
    """A stored model missing a required field: both readers say no row and log it, and
    admission asks OpenRouter live (#6)."""
    sessions = worker_sessions(session)
    stale = [{"provider_model_id": "acme/alpha", "price": None}]
    now = await database_now(session)
    session.add(
        PlatformCatalog(
            provider_id="openrouter", endpoint=_ENDPOINT, models=stale, observed_at=now
        )
    )
    session.add(
        GatewayPlatformCatalog(
            gateway_id=_GATEWAY_ID,
            provider_id="deepseek",
            models=stale,
            observed_at=now,
        )
    )
    await session.flush()
    gateway = _Gateway(_catalog(await database_now(session), "acme/alpha"))
    caplog.set_level(logging.ERROR, logger="ge_api.services.platform_catalogs")

    assert await StoredPlatformCatalog(sessions, "openrouter").read() is None
    assert (
        await stored_gateway_models(session, "deepseek", gateway_id=_GATEWAY_ID) is None
    )
    await _admit(session, _service(sessions, gateway), "acme/alpha")

    assert len(gateway.asked) == 1
    logged = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert all(any(p in m for m in logged) for p in ("openrouter", "deepseek"))


def _platform(api_app, session, tmp_path, gateway: _Gateway) -> None:
    """The owner-funded gateway route on production's catalog wiring, over *gateway*."""
    _with_meter(api_app, tmp_path, max_job_usd=50.0)
    _with_gateway_registry(api_app, smoke_proven=True, smoke_harness="mini-swe-agent")
    api_app.state.services = replace(
        api_app.state.services,
        gateway_route_lifecycle=_RecordingGatewayRouteLifecycle(),
    )
    api_app.state.model_catalogs = build_model_catalog_service(
        gateway,
        secret_store=api_app.state.services.secrets,
        stored=stored_platform_catalogs(worker_sessions(session)),
    )


def _run(effort: str | None) -> dict[str, object]:
    """A gateway-routed mini-swe-agent run of the tiered model at *effort*, or none."""
    return {
        "agents": [],
        "targets": [{"harness": "mini-swe-agent", "provider_model_id": TIERED}],
        "gateway": "litellm",
        "agent_options": {"reasoning_effort": effort} if effort else {},
        "n_attempts": 1,
        "sandbox": {"provider": "docker"},
    }


async def test_a_fresh_row_admits_a_named_effort_while_openrouter_is_down(
    client,
    api_app,
    session,
    task,  # noqa: F811
    tmp_path,
) -> None:
    """The named level is checked against the fresh row and reaches the job config; the
    live answer, here a failure, is never read."""
    gateway = _Gateway(_DOWN)
    _platform(api_app, session, tmp_path, gateway)
    await store_platform_catalog(
        session, "openrouter", _tiered(await database_now(session))
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "mini-swe-agent", "provider_model_id": TIERED}],
            "gateway": "litellm",
            "agent_options": {"reasoning_effort": "high"},
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 202, response.text
    job = await session.get(JobSubmission, response.json()["job_id"])
    assert job is not None
    assert job.harbor_job_config["agents"][0]["kwargs"]["reasoning_effort"] == "high"
    assert gateway.asked == []


async def test_a_fresh_row_refuses_a_tiered_model_named_with_no_effort(
    client,
    api_app,
    session,
    task,  # noqa: F811
    tmp_path,
) -> None:
    """The fresh row says the model lists tiers, so a launch naming no level is refused
    without a live read, where a failed live read used to wave it through."""
    gateway = _Gateway(_DOWN)
    _platform(api_app, session, tmp_path, gateway)
    await store_platform_catalog(
        session, "openrouter", _tiered(await database_now(session))
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "mini-swe-agent", "provider_model_id": TIERED}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert "needs a reasoning effort" in response.json()["detail"]
    assert gateway.asked == []


@pytest.mark.parametrize(("row", "gets"), [("fresh", 0), ("missing", 1)])
async def test_a_sixteen_task_group_asks_openrouter_at_most_once(
    client, api_app, session, users, tmp_path, row, gets
) -> None:
    """A group of 16 tasks admits each job's named level from one read: none on a fresh
    row, one on a missing row, where every job used to ask (16)."""
    gateway = _Gateway(_tiered(await database_now(session)))
    _platform(api_app, session, tmp_path, gateway)
    if row == "fresh":
        await store_platform_catalog(
            session, "openrouter", _tiered(await database_now(session))
        )
    dataset_id, tasks = await _benchmark(session, count=16)
    body = _request(dataset_id, tasks, key=f"eq-37-group-{row}")
    body["run"] = _run("high")

    response = await client.post(
        "/run-groups", json=body, headers=as_user("dev-contributor")
    )

    assert response.status_code == 202, response.text
    assert len(gateway.asked) == gets


async def test_a_refused_comparison_arm_commits_the_refreshed_row_and_no_run(
    client, api_app, session, users
) -> None:
    """A miss is stored before the first write: the request's commits carry the list and
    never a group or job of arm 1, which arm 2's refusal then rolls back."""
    request = await _versioned_codex_launch(client, session, None, enabled=True)
    gateway = _Gateway(_catalog(await database_now(session), "acme/alpha"))
    api_app.state.model_catalogs = build_model_catalog_service(
        gateway,
        secret_store=api_app.state.services.secrets,
        stored=stored_platform_catalogs(worker_sessions(session)),
    )
    body = _comparison(
        request,
        "eq-37-comparison",
        {"harness_versions": {"codex": "0.156.1"}},
        {"harness_versions": {"codex": "0.155.0"}, "models": ["openai/gpt-unlisted"]},
    )
    await session.commit()
    jobs_before = await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))
    commits: list[bool] = []

    def note(sync_session) -> None:
        """Whether this commit would write a group or job."""
        held = [*sync_session.new, *sync_session.identity_map.values()]
        commits.append(any(isinstance(o, (JobSubmission, RunGroup)) for o in held))

    sa.event.listen(session.sync_session, "before_commit", note)
    try:
        response = await client.post(
            "/run-groups/comparisons", json=body, headers=as_user(USER)
        )
    finally:
        sa.event.remove(session.sync_session, "before_commit", note)

    assert response.status_code == 409, response.text
    assert response.json()["detail"].startswith("compared version 2"), response.text
    assert len(gateway.asked) == 1
    assert commits and not any(commits), commits
    # The suite's session never rolls back; get_session does, on the refusal.
    await session.rollback()
    jobs = await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))
    assert (await _group_count(session), jobs) == (0, jobs_before)
    assert await session.get(PlatformCatalog, "openrouter", populate_existing=True)


async def test_an_own_key_launch_takes_no_price_from_a_day_old_row(
    client,
    api_app,
    session,
    task,  # noqa: F811
    tmp_path,
) -> None:
    """A day-old stored row pricing the model, with OpenRouter down, prices no own-key
    model: an Anthropic key's launch is refused, as the guide says (PR 2570 r3)."""
    credential = await _with_anthropic_byok(api_app, session, tmp_path, seen=[])
    now = await database_now(session)
    await store_platform_catalog(
        session,
        "openrouter",
        _catalog(now - PRICE_MAX_AGE, "anthropic/claude-haiku-5.5"),
    )
    gateway = _Gateway(_DOWN)
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        "Anthropic model requires a fresh credential-scoped price"
    )
    assert len(gateway.asked) == 1


def _stored_service(api_app, session, gateway: _Gateway) -> None:
    """Wire the catalogs as production does over *gateway*, OpenRouter stored."""
    api_app.state.model_catalogs = build_model_catalog_service(
        gateway,
        secret_store=api_app.state.services.secrets,
        stored=stored_platform_catalogs(worker_sessions(session)),
    )


async def test_a_rerun_refreshes_a_missing_row_before_it_locks_its_source(
    client, api_app, session, users
) -> None:
    """Run again stores a missing list before `rerun_request` takes its lock, so the
    refresh's commit before its fetch never releases that lock."""
    benchmark_id, forks = await _custom_benchmark(session, count=1)
    selection = {"mode": "subset", "task_ids": [str(forks[0].task_id)]}
    first = await _launch(client, benchmark_id, selection, "eq-37-rerun-first")
    await _finish(session, first)
    gateway = _Gateway(_catalog(await database_now(session), "acme/alpha"))
    _stored_service(api_app, session, gateway)
    scope = json.dumps(["run-group-rerun", first["group_id"]])
    commits: list[tuple[int, bool]] = []

    def note(sync_session) -> None:
        """Record the fetches so far and whether this commit holds the rerun lock."""
        held = sync_session.connection().scalar(
            sa.text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
                " AND pid = pg_backend_pid()"
                " AND ((classid::bigint << 32) | objid::bigint)"
                " = hashtextextended(:scope, 0)"
            ),
            {"scope": scope},
        )
        commits.append((len(gateway.asked), bool(held)))

    sa.event.listen(session.sync_session, "before_commit", note)
    try:
        again = await client.post(
            f"/run-groups/{first['group_id']}/rerun",
            json={"idempotency_key": "eq-37-rerun-again"},
            headers=as_user(OWNER),
        )
    finally:
        sa.event.remove(session.sync_session, "before_commit", note)

    assert again.status_code == 202, again.text
    assert len(gateway.asked) == 1
    # The suite's xact locks outlive its savepoint commits, so pg_locks shows them.
    before_fetch = [held for asked, held in commits if asked == 0]
    assert before_fetch and not any(before_fetch), commits
    assert await session.get(PlatformCatalog, "openrouter", populate_existing=True)


async def test_a_campaign_start_stores_a_missing_row_before_its_reservation(
    client, api_app, session, users
) -> None:
    """A campaign start stores a missing list before `_reserve` writes the campaign, so
    the refresh's commit before its fetch carries no campaign row."""
    request = await _versioned_codex_launch(client, session, None, enabled=True)
    base = request("unused")
    credential = await session.scalar(
        sa.select(UserCredential.credential_id).where(UserCredential.user_id == USER)
    )
    run = {
        **base["run"],
        "credential_id": str(credential),
        "models": ["openai/gpt-unlisted"],
    }
    gateway = _Gateway(_catalog(await database_now(session), "acme/alpha"))
    _stored_service(api_app, session, gateway)
    await session.commit()
    commits: list[tuple[int, bool]] = []

    def note(sync_session) -> None:
        """Record the fetches so far and whether this commit would write a campaign."""
        held = [*sync_session.new, *sync_session.identity_map.values()]
        commits.append((len(gateway.asked), any(isinstance(o, Campaign) for o in held)))

    sa.event.listen(session.sync_session, "before_commit", note)
    try:
        response = await client.post(
            "/campaigns",
            json={
                "from_ordinal": 0,
                "to_ordinal": 1,
                "idempotency_key": "eq-37-campaign",
                "run": run,
                "dataset_id": base["dataset_id"],
            },
            headers=as_user(USER),
        )
    finally:
        sa.event.remove(session.sync_session, "before_commit", note)

    assert response.status_code == 409, response.text
    assert len(gateway.asked) == 1
    before_fetch = [campaign for asked, campaign in commits if asked == 0]
    assert before_fetch and not any(before_fetch), commits
    assert await session.get(PlatformCatalog, "openrouter", populate_existing=True)


@pytest.mark.parametrize("down", [False, True], ids=["answers", "down"])
async def test_an_agent_retry_checks_its_model_against_the_list_it_primed(
    client,
    api_app,
    session,
    users,
    task,  # noqa: F811
    down: bool,
) -> None:
    """A retry fetches a missing list before it locks its source, then checks the model
    against that answer; with OpenRouter down it refuses, having asked once."""
    key = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id=USER,
        provider=CredentialProvider.OPENROUTER,
        kind=CredentialKind.API_KEY,
        label="openrouter",
        secret="sk-or-v1-retry-prime-A9x_Kd3Qw8Ex2mQw8Ex2m",
        salt="eq-37-retry-prime",
    )
    listed = _catalog(await database_now(session), "acme/alpha")
    gateway = _Gateway(listed)
    _stored_service(api_app, session, gateway)
    created = await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "agents": ["archipelago-loop"],
            "models": ["openrouter/acme/alpha"],
            "credential_id": str(key.credential_id),
            "estimated_usd": 0.0,
        },
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    source = await session.get(JobSubmission, UUID(created.json()["job_id"]))
    source.status = RunStatus.FAILED
    source.failure_stage = "agent"
    source.failure_reason = "runner_transport"
    source.failure_retryable = True
    source.finished_at = datetime.now(UTC)
    await session.execute(sa.delete(PlatformCatalog))
    gateway.catalog = _DOWN if down else listed
    gateway.asked.clear()
    await session.commit()
    events: list[tuple[str, int]] = []

    def commit(_sync_session) -> None:
        """Record a commit and the fetches made before it."""
        events.append(("commit", len(gateway.asked)))

    def lock(_connection, _cursor, statement, *_rest) -> None:
        """Record the read that locks the source job and the fetches made before it."""
        if "FROM job_submissions" in statement and "FOR NO KEY UPDATE" in statement:
            events.append(("lock", len(gateway.asked)))

    connection = (await session.connection()).sync_connection
    sa.event.listen(session.sync_session, "before_commit", commit)
    sa.event.listen(connection, "before_cursor_execute", lock)
    try:
        retried = await client.post(
            f"/jobs/{source.job_id}/retry-agent", headers=as_user(USER)
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", lock)
        sa.event.remove(session.sync_session, "before_commit", commit)

    if down:
        assert retried.status_code == 409, retried.text
        assert "openrouter catalog provider_unavailable" in retried.text
    else:
        assert retried.status_code == 202, retried.text
    # The model check reads the answer the prime fetched instead of asking again.
    assert len(gateway.asked) == 1
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert (stored is None) is down
    locked = next(at for at, (what, _) in enumerate(events) if what == "lock")
    # The fetch, and every commit before it, comes before the source job's lock.
    assert events[locked] == ("lock", 1), events
    before_fetch = [
        at for at, (what, asked) in enumerate(events) if what == "commit" and asked == 0
    ]
    assert before_fetch and max(before_fetch) < locked, events


async def test_a_gateway_harbor_check_admits_its_option_from_a_fresh_row(
    session,
) -> None:
    """A Harbor check's gateway pick admits its effort against a row under a day old,
    with no live request, while OpenRouter is down."""
    from ge_api.services.harbor_checks import _checker_kwargs
    from ge_api.services.plugin_runs import PluginPick

    sessions = worker_sessions(session)
    now = await database_now(session)
    await store_platform_catalog(session, "openrouter", _tiered(now))
    gateway = _Gateway(_DOWN)
    model = f"openrouter/{TIERED}"
    pick = PluginPick("goose", model, None, {"reasoning_effort": "high"}, None)

    kwargs = await _checker_kwargs(
        session, _service(sessions, gateway), "goose", pick, model
    )

    assert kwargs == {"reasoning_effort": "high"}
    assert gateway.asked == []


class _AccountListingRequests(list):
    """Requests from `_with_anthropic_byok`, with their submit-session state."""

    def __init__(self, session) -> None:
        """Track the submit session whenever the real account transport is called."""
        super().__init__()
        self.session = session
        self.open_transactions: list[bool] = []

    def append(self, request) -> None:
        """Record whether account listing started inside a request transaction."""
        self.open_transactions.append(self.session.in_transaction())
        super().append(request)


@pytest.mark.parametrize(
    "catalog_state", ["stored-price", "missing-price", "missing-row", "expired-row"]
)
async def test_a_four_task_own_key_group_borrows_a_fresh_price_once(
    client, api_app, session, users, tmp_path, catalog_state: str
) -> None:
    """Four children keep a stored price or share one public refresh on a miss."""
    account_requests = _AccountListingRequests(session)
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    now = await database_now(session)
    model = "anthropic/claude-haiku-5.5"
    refresh = catalog_state != "stored-price"
    observed_at = now - timedelta(hours=1)
    if catalog_state == "expired-row":
        observed_at = now - PRICE_MAX_AGE
    if catalog_state != "missing-row":
        stored_model = "acme/alpha" if catalog_state == "missing-price" else model
        await store_platform_catalog(
            session, "openrouter", _catalog(observed_at, stored_model)
        )
    await session.commit()
    gateway = _Gateway(
        _catalog(
            await database_now(session),
            model,
            price="0.000007",
        )
        if refresh
        else _DOWN
    )
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    dataset_id, tasks = await _benchmark(session, count=4)
    body = _request(dataset_id, tasks, key=f"eq-37-own-key-four-{catalog_state}")
    run = {
        "targets": [
            {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
        "sandbox": {"provider": "docker"},
    }
    body["run"] = run
    with statement_log(session) as statements:
        response = await client.post(
            "/run-groups", json=body, headers=as_user("dev-contributor")
        )

    assert response.status_code == 202, response.text
    assert account_requests.open_transactions == [False]
    assert len(gateway.asked) == int(refresh)
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert stored is not None
    rate = 0.000007 if refresh else 0.000002
    if refresh:
        assert stored.observed_at > now
        writes = [
            match[1]
            for statement in statements
            if (
                match := re.match(
                    r"\s*(?:insert into|update) "
                    r"(platform_catalogs|run_groups|job_submissions)\b",
                    statement.lower(),
                )
            )
        ]
        assert writes and writes[0] == "platform_catalogs", writes
        assert {"run_groups", "job_submissions"} <= set(writes)
    else:
        assert stored.observed_at == observed_at
    routes = list(await session.scalars(sa.select(JobGatewayRoute)))
    assert len(routes) == 4
    assert {
        (
            route.model,
            route.catalog_observed_at,
            route.input_cost_per_token,
            route.output_cost_per_token,
            route.cache_read_input_token_cost,
        )
        for route in routes
    } == {("anthropic/claude-haiku-5-5", stored.observed_at, rate, rate, 0.0000002)}

    if refresh:
        await store_platform_catalog(
            session, "openrouter", _catalog(await database_now(session), "acme/alpha")
        )
        await session.commit()
        account_count = len(account_requests)
        replay = await client.post(
            "/run-groups", json=body, headers=as_user("dev-contributor")
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["group_id"] == response.json()["group_id"]
        conflict = await client.post(
            "/run-groups",
            json={**body, "run": {**run, "n_attempts": 2}},
            headers=as_user("dev-contributor"),
        )
        assert conflict.status_code == 409, conflict.text
        assert "idempotency key belongs to another run intent" in conflict.text
        assert (len(account_requests), len(gateway.asked)) == (account_count, 1)


async def test_a_cold_group_replay_skips_public_pricing(
    client, api_app, session, users
) -> None:
    """An existing group key replays without refreshing a missing public catalog."""
    public = _catalog(await database_now(session), "acme/alpha")
    await store_platform_catalog(session, "openrouter", public)
    gateway = _Gateway(public)
    _stored_service(api_app, session, gateway)
    dataset_id, tasks = await _benchmark(session, count=1)
    body = _request(dataset_id, tasks, key="cold-group-replay")
    headers = as_user(OWNER)
    first = await client.post("/run-groups", json=body, headers=headers)
    assert first.status_code == 202, first.text
    assert gateway.asked == []
    await session.execute(
        sa.delete(PlatformCatalog).where(PlatformCatalog.provider_id == "openrouter")
    )
    await session.commit()

    with statement_log(session) as statements:
        replay = await client.post("/run-groups", json=body, headers=headers)

    assert replay.status_code == 202, replay.text
    assert replay.json()["group_id"] == first.json()["group_id"]
    assert gateway.asked == []
    launch_writes = [
        statement
        for statement in statements
        if re.match(
            r"\s*(?:insert into|update|delete from) "
            r"(?:run_groups|run_group_jobs|run_group_tasks|run_group_attempt_slots|"
            r"job_submissions)\b",
            statement.lower(),
        )
    ]
    assert launch_writes == []


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("/jobs", id="job"),
        pytest.param("/run-groups", id="run-group"),
        pytest.param("/run-groups/comparisons", id="comparison"),
    ],
)
@pytest.mark.parametrize(
    "catalog_state",
    ["warm", "absent"],
    ids=["warm-public-row", "absent-public-row"],
)
async def test_a_missing_launch_source_refuses_before_own_key_price_lookup(
    client, api_app, session, users, tmp_path, path: str, catalog_state: str
) -> None:
    """A missing task or dataset keeps its refusal and uses no live price preflight."""
    account_requests = []
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    now = await database_now(session)
    if catalog_state == "warm":
        await store_platform_catalog(session, "openrouter", _catalog(now, "acme/alpha"))
    await session.commit()
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert (stored is not None) is (catalog_state == "warm")
    gateway = _Gateway(_catalog(now, "anthropic/claude-haiku-5.5"))
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    run = {
        "targets": [
            {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
        "sandbox": {"provider": "docker"},
    }
    source_id = str(uuid4())
    group = {
        "dataset_id": source_id,
        "selection": {"mode": "all"},
        "idempotency_key": "missing-own-key-source",
    }
    bodies = {
        "/jobs": {"task_id": source_id, **run},
        "/run-groups": {**group, "run": run},
        "/run-groups/comparisons": {**group, "runs": [run, run]},
    }
    response = await client.post(
        path, json=bodies[path], headers=as_user("dev-contributor")
    )

    assert response.status_code == 404, response.text
    assert source_id in response.json()["detail"]
    assert (len(account_requests), len(gateway.asked)) == (0, 0)


async def test_a_cold_refused_non_ready_own_key_rerun_skips_public_refresh(
    client, api_app, session, users, tmp_path
) -> None:
    """A still-running own-key group keeps its refusal before a cold public refresh."""
    account_requests = []
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    now = await database_now(session)
    public = _catalog(now, "anthropic/claude-haiku-5.5")
    await store_platform_catalog(session, "openrouter", public)
    gateway = _Gateway(public)
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    benchmark_id, _ = await _custom_benchmark(session, count=1)
    body = {
        "custom_benchmark_id": str(benchmark_id),
        "selection": {"mode": "all"},
        "idempotency_key": "eq-37-cold-unsettled-rerun-source",
        "run": {
            "targets": [
                {
                    "harness": "goose",
                    "provider_model_id": "anthropic/claude-haiku-5-5",
                }
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
            "sandbox": {"provider": "docker"},
        },
    }
    launched = await client.post("/run-groups", json=body, headers=as_user(OWNER))
    assert launched.status_code == 202, launched.text
    assert account_requests and gateway.asked == []

    await session.execute(
        sa.delete(PlatformCatalog).where(PlatformCatalog.provider_id == "openrouter")
    )
    await session.commit()
    gateway.asked.clear()
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert stored is None
    account_count = len(account_requests)

    refused = await client.post(
        f"/run-groups/{launched.json()['group_id']}/rerun",
        json={"idempotency_key": "eq-37-cold-unsettled-rerun"},
        headers=as_user(OWNER),
    )

    assert refused.status_code == 409, refused.text
    assert "this run is still going" in refused.json()["detail"]
    assert (len(account_requests), len(gateway.asked)) == (account_count, 0)
    assert await session.scalar(sa.select(sa.func.count(RunGroup.group_id))) == 1
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert stored is None


async def test_a_foreign_key_is_refused_without_price_lookups(
    client, api_app, session, users, tmp_path
) -> None:
    """Only the credential owner may use a key or ask for its pricing at submit."""
    account_requests = []
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    now = await database_now(session)
    await store_platform_catalog(session, "openrouter", _catalog(now, "acme/alpha"))
    gateway = _Gateway(_catalog(now, "anthropic/claude-haiku-5.5"))
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    _, [public_task] = await _benchmark(session, count=1)

    response = await client.post(
        "/jobs",
        json={
            "task_id": str(public_task.task_id),
            "targets": [
                {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
            ],
            "credential_id": str(credential.credential_id),
            "gateway": "litellm",
        },
        headers=as_user("dev-reviewer"),
    )

    assert response.status_code == 403, response.text
    assert (
        response.json()["detail"]
        == "a credential belongs to the user who registered it"
    )
    assert (len(account_requests), len(gateway.asked)) == (0, 0)
    assert await session.scalar(sa.select(sa.func.count(JobSubmission.job_id))) == 0


@pytest.mark.parametrize(
    "row", ["missing_model", "old_price", "still_absent", "public_down"]
)
async def test_an_own_key_price_miss_fetches_once_before_the_job_is_written(
    client,
    api_app,
    session,
    task,  # noqa: F811
    tmp_path,
    row,
) -> None:
    """Price misses refresh before submit writes; down or unpriced rows refuse."""
    account_requests = _AccountListingRequests(session)
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    now = await database_now(session)
    snapshot = _catalog(
        now,
        "anthropic/claude-haiku-5.5" if row == "old_price" else "acme/alpha",
    )
    if row == "old_price":
        model = snapshot.models[0]
        assert model.price is not None
        snapshot = replace(
            snapshot,
            models=(
                replace(
                    model,
                    price=replace(model.price, observed_at=now - PRICE_MAX_AGE),
                ),
            ),
        )
    await store_platform_catalog(session, "openrouter", snapshot)
    await session.commit()
    models_before = await session.scalar(
        sa.select(PlatformCatalog.models).where(
            PlatformCatalog.provider_id == "openrouter"
        )
    )
    held: list[bool] = []

    class _Watching(_Gateway):
        """The public list recording whether its request holds a transaction."""

        async def list_models(self, credential, freshness):
            """Record the real submit session's state before answering."""
            held.append(session.in_transaction())
            return await super().list_models(credential, freshness)

    gateway = _Watching(
        _DOWN
        if row == "public_down"
        else _catalog(
            now,
            "acme/alpha" if row == "still_absent" else "anthropic/claude-haiku-5.5",
            price="0.000007",
        )
    )
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )

    body = {
        "task_id": str(task.task_id),
        "targets": [
            {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    headers = as_user("dev-contributor")
    jobs_before = await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))
    routes_before = await session.scalar(
        sa.select(sa.func.count(JobGatewayRoute.job_id))
    )
    response = await client.post("/jobs", json=body, headers=headers)
    assert response.status_code == (
        409 if row in {"still_absent", "public_down"} else 202
    ), response.text
    assert len(gateway.asked) == 1
    assert held == [False]
    if row == "public_down":
        assert account_requests and account_requests.open_transactions == [False]
    stored = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert stored is not None
    if row == "public_down":
        assert (stored.observed_at, stored.models) == (now, models_before)
    else:
        assert stored.observed_at > now
    if row in {"still_absent", "public_down"}:
        detail = "Anthropic model requires a fresh credential-scoped price"
        assert response.json()["detail"] == detail
        if row == "still_absent":
            again = await client.post("/jobs", json=body, headers=headers)
            assert again.status_code == 409, again.text
            assert again.json()["detail"] == detail
            assert len(gateway.asked) == 2
            assert held == [False, False]
        assert (
            await session.scalar(sa.select(sa.func.count(JobSubmission.job_id)))
            == jobs_before
        )
        assert (
            await session.scalar(sa.select(sa.func.count(JobGatewayRoute.job_id)))
            == routes_before
        )
    else:
        route = await session.get(JobGatewayRoute, response.json()["job_id"])
        assert route is not None
        assert route.catalog_observed_at == stored.observed_at
        assert route.input_cost_per_token == 0.000007
        assert route.output_cost_per_token == 0.000007
        assert route.cache_read_input_token_cost == 0.0000002
        replay = await client.post("/jobs", json=body, headers=headers)
        assert replay.status_code == 202, replay.text
        assert replay.json()["job_id"] == response.json()["job_id"]
        assert account_requests.open_transactions == [False]
        assert len(gateway.asked) == 1


async def test_a_comparison_lists_same_provider_keys_before_refreshing_a_missing_quote(
    client, api_app, session, users, bundle_storage, tmp_path
) -> None:
    """A fresh public row missing arm one's quote refreshes once after each exact key
    was listed outside the request transaction, preserving each arm's own route."""
    account_requests = _AccountListingRequests(session)
    first_secret = "sk-ant-api03-test-key-A9x_Kd3Qw8Ex2mQw8Ex2m"
    second_secret = "sk-ant-api03-test-key-B9y_Kd3Qw8Ex2mQw8Ex2m"
    first_credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    second_credential = await register_credential(
        session,
        api_app.state.services.secrets,
        user_id=OWNER,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="anthropic-second",
        secret=second_secret,
        salt="comparison-second-anthropic",
    )
    benchmark_id, [comparison_task] = await draft_fixtures._benchmark(
        session, bundle_storage, count=1
    )
    draft = await draft_fixtures._draft(
        session,
        bundle_storage,
        comparison_task,
        {"instruction.md": b"Use the revised task.\n"},
    )

    listed_ids = {
        first_secret: "claude-haiku-5-5",
        second_secret: "claude-sonnet-5-5",
    }
    recorded = json.loads(ANTHROPIC_MODELS_BODY)

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve each credential only the model in its recorded account list."""
        account_requests.append(request)
        selected = listed_ids[request.headers["x-api-key"]]
        return httpx.Response(
            200,
            json={
                **recorded,
                "data": [
                    model for model in recorded["data"] if model["id"] == selected
                ],
            },
        )

    api_app.state.model_catalogs._sources["anthropic"] = AnthropicModelsCatalog(
        MODEL_PROVIDERS["anthropic"],
        api_app.state.services.secrets,
        transport=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )

    now = await database_now(session)
    await store_platform_catalog(
        session,
        "openrouter",
        _catalog(now, "anthropic/claude-sonnet-5.5", price="0.000003"),
    )
    await session.commit()
    haiku_catalog = _catalog(now, "anthropic/claude-haiku-5.5", price="0.000007")
    sonnet_catalog = _catalog(now, "anthropic/claude-sonnet-5.5", price="0.000013")
    public = replace(
        haiku_catalog,
        models=(*haiku_catalog.models, *sonnet_catalog.models),
        provider_total=2,
    )
    gateway = _Gateway(public)
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )

    shared_run = {"gateway": "litellm", "sandbox": {"provider": "docker"}}

    def run(credential: UserCredential, model: str, task_drafts: dict | None = None):
        """One exact own-key run arm on Goose."""
        return {
            **shared_run,
            "targets": [{"harness": "goose", "provider_model_id": model}],
            "credential_id": str(credential.credential_id),
            **({"task_drafts": task_drafts} if task_drafts else {}),
        }

    body = {
        "custom_benchmark_id": str(benchmark_id),
        "selection": {"mode": "all"},
        "idempotency_key": "same-provider-account-comparison",
        "runs": [
            run(
                first_credential,
                "anthropic/claude-haiku-5-5",
                {str(comparison_task.task_id): draft_fixtures._pick(draft)},
            ),
            run(second_credential, "anthropic/claude-sonnet-5-5"),
        ],
    }

    initial = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert initial is not None
    assert [model["provider_model_id"] for model in initial.models] == [
        "anthropic/claude-sonnet-5.5"
    ]

    response = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(OWNER)
    )

    assert response.status_code == 202, response.text
    assert [request.headers["x-api-key"] for request in account_requests] == [
        first_secret,
        second_secret,
    ]
    assert account_requests.open_transactions == [False, False]
    assert gateway.asked == [FreshnessRequirement.ADMISSION_FRESH]
    refreshed = await session.get(PlatformCatalog, "openrouter", populate_existing=True)
    assert refreshed is not None and refreshed.observed_at > now
    assert {model["provider_model_id"] for model in refreshed.models} == {
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-sonnet-5.5",
    }

    routes = list(await session.scalars(sa.select(JobGatewayRoute)))
    assert [
        (
            route.credential_id,
            route.model,
            route.input_cost_per_token,
            route.output_cost_per_token,
        )
        for route in sorted(routes, key=lambda route: route.model)
    ] == [
        (
            first_credential.credential_id,
            "anthropic/claude-haiku-5-5",
            0.000007,
            0.000007,
        ),
        (
            second_credential.credential_id,
            "anthropic/claude-sonnet-5-5",
            0.000013,
            0.000013,
        ),
    ]


async def test_active_own_key_replay_primes_a_missing_quote_for_its_successor(
    client,
    api_app,
    session,
    task,  # noqa: F811
    tmp_path,
    monkeypatch,
) -> None:
    """Refresh the missing public price before an active job ends under the lock."""
    account_requests = _AccountListingRequests(session)
    credential = await _with_anthropic_byok(
        api_app, session, tmp_path, seen=account_requests
    )
    public_model = "anthropic/claude-haiku-5.5"
    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), public_model)
    )
    await session.commit()
    refresh_transactions = []

    class Gateway(_Gateway):
        """Record the request transaction state before the public refresh."""

        async def list_models(self, credential, freshness):
            """Return the public price and note whether the request holds a lock."""
            refresh_transactions.append(session.in_transaction())
            return await super().list_models(credential, freshness)

    gateway = Gateway(
        _catalog(await database_now(session), public_model, price="0.000011")
    )
    api_app.state.model_catalogs._sources["openrouter"] = GatewayCatalogSource(
        MODEL_PROVIDERS["openrouter"],
        gateway,
        stored=StoredPlatformCatalog(worker_sessions(session), "openrouter"),
    )
    body = {
        "task_id": str(task.task_id),
        "targets": [
            {"harness": "goose", "provider_model_id": "anthropic/claude-haiku-5-5"}
        ],
        "credential_id": str(credential.credential_id),
        "gateway": "litellm",
    }
    headers = as_user("dev-contributor")
    original = await client.post("/jobs", json=body, headers=headers)
    assert original.status_code == 202, original.text
    active_id = UUID(original.json()["job_id"])
    assert gateway.asked == []
    active_route = await session.get(JobGatewayRoute, active_id)
    assert active_route is not None and active_route.input_cost_per_token == 0.000002

    await store_platform_catalog(
        session, "openrouter", _catalog(await database_now(session), "acme/alpha")
    )
    await session.commit()
    lock = job_service._lock_submission_scope

    async def terminalize_after_lock(in_session, **kwargs):
        """End the active job between optimistic preflight and cleanup under lock."""
        await lock(in_session, **kwargs)
        await in_session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == active_id)
            .values(status=RunStatus.SUCCEEDED)
        )

    monkeypatch.setattr(job_service, "_lock_submission_scope", terminalize_after_lock)
    successor = await client.post("/jobs", json=body, headers=headers)

    assert successor.status_code == 202, successor.text
    successor_id = UUID(successor.json()["job_id"])
    assert successor_id != active_id
    assert gateway.asked == [FreshnessRequirement.ADMISSION_FRESH]
    assert refresh_transactions == [False]
    assert account_requests.open_transactions == [False, True]
    route = await session.get(JobGatewayRoute, successor_id)
    assert route is not None and route.input_cost_per_token == 0.000011
