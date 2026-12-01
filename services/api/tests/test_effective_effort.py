"""The label for a run group's effort, and the per-configuration store behind it."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from analyze_board_support import _boards
from custom_benchmark_leaderboard_support import _launch, _read
from custom_benchmark_rounds_api_support import FINISHED, OWNER, _benchmark, _trial
from leaderboard_model_groups_support import _body, _group, _settings, _setup_row, _url
from payload_key_writers_support import SUMMARY as RETAINED
from test_attempt_outcome_backfill_replacements import _batch_job
from test_attempt_outcome_ingest import _trial_result

from ge_api.db.tables import ConfigurationObservedEfforts, Job, Trial
from ge_api.services import results
from ge_api.services.effective_effort import (
    DEFAULT_EFFORT_LABEL,
    effective_effort,
    logged_levels,
    observed_efforts,
    record_observed_efforts,
    slug_tier,
)
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, round_identity_digest
from ge_api.services.results import ingest_trial_result
from ge_api.services.trial_projection import trial_read
from ge_api.testing import as_user, build_setup, drain_score_queue, stored_setup
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role

DIGEST = "sha256:" + "a" * 64
#: The summary key that marks a job inventory short of its expected trials.
INCOMPLETE = "missing_trajectory_inventory"


@pytest.mark.parametrize(
    ("request_", "levels", "expected"),
    [
        ("high", ("medium",), "high"),
        (PROVIDER_DEFAULT, ("medium",), "medium"),
        (PROVIDER_DEFAULT, ("low", "medium"), "Mixed (low, medium)"),
        (PROVIDER_DEFAULT, (), DEFAULT_EFFORT_LABEL),
        (PROVIDER_DEFAULT, ("low", "low"), "low"),
    ],
)
def test_effective_effort_truth_table(request_, levels, expected) -> None:
    """An explicit request stays; a default shows what ran, mixed only if it differs."""
    assert effective_effort(request_, levels) == expected


def test_a_suffixed_agy_slug_fixes_its_tier_and_a_bare_one_does_not() -> None:
    """`gemini-3.8-flash-high` ran at high (375 prod trials); a bare slug none."""
    assert slug_tier("antigravity-cli", "gemini-3.8-flash-high") == "high"
    assert slug_tier("antigravity-cli", "gemini-3.8-flash") is None
    assert slug_tier("antigravity-cli", "claude-sonnet-4-6") is None
    assert slug_tier("claude-code", "claude-haiku-5-5") is None
    assert logged_levels("antigravity-cli", "gemini-3.8-flash-high", ("low",)) == {
        "high"
    }
    assert logged_levels("antigravity-cli", "gemini-3.8-flash") == set()


async def test_recording_a_level_unions_and_skips_a_known_one(session) -> None:
    """A level already stored costs no write; a new one is added to the row."""
    statements: list[str] = []

    def capture(conn, cursor, statement, *_):
        """Collect every statement the session runs."""
        statements.append(statement)

    engine = session.bind.sync_engine
    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        assert await record_observed_efforts(session, DIGEST, ("medium",)) is True
        first = len([s for s in statements if s.startswith("INSERT")])
        assert await record_observed_efforts(session, DIGEST, ("medium",)) is False
        assert len([s for s in statements if s.startswith("INSERT")]) == first
        assert await record_observed_efforts(session, DIGEST, ("low",)) is True
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert await observed_efforts(session, [DIGEST, "sha256:" + "b" * 64]) == {
        DIGEST: ("low", "medium")
    }
    assert await record_observed_efforts(session, DIGEST, ()) is False


def _claude_result(trial_id, effort_kwarg=None):
    """A Claude Code Haiku 5.5 trial's result document."""
    result = _trial_result(trial_id, usage=412, rewards={"reward": 1.0})
    result["agent_info"] = {
        "name": "claude-code",
        "version": "2.1.309",
        "model_info": {"name": "claude-haiku-5-5", "provider": "anthropic"},
    }
    kwargs = {"version": "2.1.309"}
    if effort_kwarg:
        kwargs["reasoning_effort"] = effort_kwarg
    result["config"] = {
        "agent": {
            "name": "claude-code",
            "model_name": "anthropic/claude-haiku-5-5",
            "kwargs": kwargs,
        }
    }
    return result


async def _ingest_claude(session, users, *, efforts, effort_kwarg=None):
    """Ingest a Claude Code Haiku 5.5 trial as the platform records one."""
    trial_id = uuid4()
    await ingest_trial_result(
        session,
        _claude_result(trial_id, effort_kwarg),
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        _evidence=results._TrialEvidence(
            authority="host_attested", reasoning_efforts=efforts
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    return trial


async def test_ingest_stores_the_level_without_moving_the_request_or_digest(
    session, users
) -> None:
    """Haiku 5.5 run with no flag: the stored request and digest are what they were."""
    bare = await _ingest_claude(session, users, efforts=())
    logged = await _ingest_claude(session, users, efforts=("medium",))
    assert logged.evaluation_config is not None
    assert logged.evaluation_config["reasoning_effort"] == PROVIDER_DEFAULT
    assert logged.evaluation_config == bare.evaluation_config
    assert logged.evaluation_config_digest == bare.evaluation_config_digest
    assert await observed_efforts(session, [logged.evaluation_config_digest]) == {
        logged.evaluation_config_digest: ("medium",)
    }


async def test_ingest_stores_no_level_for_an_explicit_request(session, users) -> None:
    """Only a configuration that left the level to the CLI gets a row."""
    trial = await _ingest_claude(session, users, efforts=("high",), effort_kwarg="high")
    assert trial.evaluation_config is not None
    assert trial.evaluation_config["reasoning_effort"] != PROVIDER_DEFAULT
    assert await observed_efforts(session, [trial.evaluation_config_digest]) == {}
    count = await session.scalar(
        sa.select(sa.func.count()).select_from(ConfigurationObservedEfforts)
    )
    assert count == 0


async def test_a_replayed_trial_labels_its_configuration_too(session, users) -> None:
    """A replay gives an old trial its levels, so the digest boards read gets them."""
    trial = await _ingest_claude(session, users, efforts=())
    digest = trial.evaluation_config_digest
    job = Job(job_id=uuid4(), harbor_payload={})
    assert await observed_efforts(session, [digest]) == {}
    evidence = results._TrialEvidence(
        authority="host_attested",
        retained_metrics=RETAINED,
        reasoning_efforts=("medium",),
    )

    await results._backfill_replayed_usage(
        session,
        job,
        [results._TrialCandidate({"id": str(trial.trial_id)}, evidence)],
        None,
        None,
    )

    assert trial.harbor_payload[results.RETAINED_REASONING_EFFORTS_KEY] == ["medium"]
    assert await observed_efforts(session, [digest]) == {digest: ("medium",)}


async def _stored_job(session, *trials: Trial) -> Job:
    """A stored job holding *trials*, as receipt validation hands the replay."""
    job_id = await _batch_job(session)
    for trial in trials:
        trial.job_id = job_id
    await session.flush()
    job = await session.get(Job, job_id)
    assert job is not None
    job.n_total_trials = len(trials)
    await session.flush()
    return job


async def test_a_replay_writes_the_trial_row_before_its_digest_row(
    engine, session, users
) -> None:
    """Ingest writes a trial before its digest row, so a replay does too and the two
    never lock the rows in opposite orders."""
    trial = await _ingest_claude(session, users, efforts=())
    evidence = results._TrialEvidence(
        authority="host_attested",
        retained_metrics=RETAINED,
        reasoning_efforts=("medium",),
    )
    written: list[str] = []

    def record(conn, cursor, statement, *_) -> None:
        """Keep each statement that writes either row, in the order it was sent."""
        if statement.startswith("UPDATE trials "):
            written.append("trials")
        elif statement.startswith("INSERT INTO configuration_observed_efforts "):
            written.append("configuration_observed_efforts")

    job = await _stored_job(session, trial)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await results._backfill_replayed_usage(
            session,
            job,
            [results._TrialCandidate({"id": str(trial.trial_id)}, evidence)],
            None,
            None,
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert "configuration_observed_efforts" in written
    assert written.index("trials") < written.index("configuration_observed_efforts")
    assert not job.harbor_payload[RETAINED_METRICS_KEY].get(INCOMPLETE)


async def test_a_replay_writes_every_trial_row_before_any_digest_row(
    engine, session, users
) -> None:
    """A replay holds a digest row to its commit, so it writes each trial first: a trial
    it then waited on could be held by a writer waiting on that digest."""
    trials = [await _ingest_claude(session, users, efforts=()) for _ in range(2)]
    digest = trials[0].evaluation_config_digest
    assert digest == trials[1].evaluation_config_digest
    # Each trial adds a level of its own to the digest the two share.
    evidence = [
        results._TrialEvidence(
            authority="host_attested",
            retained_metrics=RETAINED,
            reasoning_efforts=(level,),
        )
        for level in ("medium", "low")
    ]
    written: list[str] = []

    def record(conn, cursor, statement, *_) -> None:
        """Keep each statement that writes either row, in the order it was sent."""
        if statement.startswith("UPDATE trials "):
            written.append("trials")
        elif statement.startswith("INSERT INTO configuration_observed_efforts "):
            written.append("configuration_observed_efforts")

    job = await _stored_job(session, *trials)
    sa.event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await results._backfill_replayed_usage(
            session,
            job,
            [
                results._TrialCandidate({"id": str(trial.trial_id)}, found)
                for trial, found in zip(trials, evidence, strict=True)
            ],
            None,
            None,
        )
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert written.count("trials") == 2
    assert "configuration_observed_efforts" in written
    last_trial = max(i for i, kind in enumerate(written) if kind == "trials")
    assert last_trial < written.index("configuration_observed_efforts")
    assert not job.harbor_payload[RETAINED_METRICS_KEY].get(INCOMPLETE)
    assert await observed_efforts(session, [digest]) == {digest: ("low", "medium")}


async def _ran(session, run, task, levels, *, request=PROVIDER_DEFAULT, at=FINISHED):
    """A trial stored as `ingest_trial_result` stores one (`results.py`): the request,
    the digest over it, and the levels its log stated, under that digest."""
    _job, trial = await _trial(session, run, task, finished_at=at)
    document = {**trial.evaluation_config, "reasoning_effort": request}
    trial.evaluation_config = document
    trial.evaluation_config_digest = round_identity_digest(document)
    await record_observed_efforts(session, trial.evaluation_config_digest, levels)
    await session.flush()
    return trial


@pytest.mark.parametrize(
    ("request_", "levels", "shown"),
    [
        (PROVIDER_DEFAULT, ("medium",), "medium"),
        (PROVIDER_DEFAULT, (), DEFAULT_EFFORT_LABEL),
        ("high", ("low",), "high"),
    ],
)
async def test_a_board_row_shows_the_level_its_run_group_ran_at(
    client, session, users, request_, levels, shown
) -> None:
    """A default shows its logged level or the shared label; a request stays as sent."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _ran(session, run, task, levels, request=request_)
    configuration = (await _read(client, benchmark)).json()["items"][0]["configuration"]
    assert configuration["reasoning_effort"] == request_
    assert configuration["effective_reasoning_effort"] == shown


async def test_a_level_is_found_under_the_digest_the_trials_were_stored_with(
    client, session, users
) -> None:
    """The row is keyed by the stored digest, not one recomputed from the document."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    stored = "sha256:" + "5" * 64
    for task in tasks:
        _job, trial = await _trial(session, run, task)
        trial.evaluation_config = {
            **trial.evaluation_config,
            "reasoning_effort": PROVIDER_DEFAULT,
        }
        trial.evaluation_config_digest = stored
    await record_observed_efforts(session, stored, ("xhigh",))
    await session.flush()
    configuration = (await _read(client, benchmark)).json()["items"][0]["configuration"]
    assert configuration["effective_reasoning_effort"] == "xhigh"


@pytest.mark.parametrize(
    ("levels", "shown"),
    [(("medium", "medium"), "medium"), (("medium", "low"), "Mixed (low, medium)")],
)
async def test_a_model_row_spanning_digests_is_mixed_only_when_they_differ(
    client, session, users, levels, shown
) -> None:
    """Two rounds on two harness versions pool into one row, which shows the union."""
    benchmark, tasks = await _benchmark(session, 2)
    for day, (version, level) in enumerate(
        zip(("1.0.0", "2.0.0"), levels, strict=True)
    ):
        run = await _launch(session, benchmark, tasks, tasks)
        for task in tasks:
            trial = await _ran(
                session, run, task, (level,), at=FINISHED + timedelta(days=day)
            )
            document = {**trial.evaluation_config, "harness_version": version}
            trial.evaluation_config = document
            trial.evaluation_config_digest = round_identity_digest(document)
            await record_observed_efforts(
                session, trial.evaluation_config_digest, (level,)
            )
    url = _url(benchmark)
    settings = await _settings(client, url)
    group = _group(reasoning_effort=PROVIDER_DEFAULT)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [group])
    )
    assert saved.status_code == 200, saved.text
    await build_setup(session, await _setup_row(session, benchmark))
    [row] = (await client.get(url, headers=as_user(OWNER))).json()["items"]
    assert row["completed_rounds"] == 2
    assert row["configuration"]["effective_reasoning_effort"] == shown


async def test_a_model_page_stored_before_the_field_shows_the_shared_label(
    client, session, users
) -> None:
    """A page the build stored before this field existed parses and reads the shared
    label for a default request, never the raw sentinel."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _ran(session, run, task, (), request="high")
    url = _url(benchmark)
    settings = await _settings(client, url)
    saved = await client.put(
        f"{url}/settings", headers=as_user(OWNER), json=_body(settings, [_group()])
    )
    assert saved.status_code == 200, saved.text
    setup = await _setup_row(session, benchmark)
    await build_setup(session, setup)
    stored = await stored_setup(session, setup)
    old = deepcopy(stored.page)
    rows = old["items"] + old["incomplete"]
    assert rows
    for row in rows:
        row["configuration"]["reasoning_effort"] = PROVIDER_DEFAULT
        del row["configuration"]["effective_reasoning_effort"]
    stored.page = old
    await session.flush()
    page = (await client.get(url, headers=as_user(OWNER))).json()
    shown = {r["configuration"]["effective_reasoning_effort"] for r in page["items"]}
    assert shown == {DEFAULT_EFFORT_LABEL}


async def test_the_model_editor_offers_each_identity_with_its_level(
    client, session, users
) -> None:
    """The editor's choices carry the request and the level its runs ran at."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _ran(session, run, task, ("medium",))
    settings = await _settings(client, _url(benchmark))
    [choice] = settings["models"]
    assert choice["reasoning_effort"] == PROVIDER_DEFAULT
    assert choice["effective_reasoning_effort"] == "medium"


def test_a_level_does_not_move_a_rounds_published_digest() -> None:
    """Round completion matches a panel by this digest, so the level shown stays out."""
    from ge_api.services.dataset_leaderboard import progress_configuration

    document = {
        "model_provider": "self-hosted",
        "model_name": "unsloth/model",
        "model_load_settings": {"llama_extra_args": ["--api-key", "sk-SECRET-1"]},
        "harness": "codex",
        "harness_version": "0.155.0",
        "reasoning_effort": PROVIDER_DEFAULT,
        "agent_options": {},
        "environment": {"type": "docker", "source_build": False},
    }
    stored = "sha256:" + "1" * 64
    asked = progress_configuration(document, stored, [], [], levels=())
    ran = progress_configuration(document, stored, [], [], levels=("medium",))
    assert (asked.effective_reasoning_effort, ran.effective_reasoning_effort) == (
        DEFAULT_EFFORT_LABEL,
        "medium",
    )
    assert asked.digest == ran.digest != stored


def test_a_level_does_not_move_a_grouped_rows_published_digest() -> None:
    """A grouped row hashes its whole configuration; the level shown stays out."""
    from leaderboard_sort_support import _rows

    from ge_api.services.leaderboard_groups import merge_original_configurations

    digests = set()
    for level in ("low", "medium"):
        row = _rows(a={})[0]
        row.configuration.effective_reasoning_effort = level
        merge_original_configurations(row, [], {})
        digests.add(row.configuration.digest)
    assert len(digests) == 1


@pytest.mark.parametrize(("efforts", "shown"), [(("medium",), "medium"), ((), None)])
async def test_a_trial_read_shows_the_level_its_own_log_stated(
    session, users, efforts, shown
) -> None:
    """A Claude Code trial sent no flag: its read names the level, else the label."""
    trial = await _ingest_claude(session, users, efforts=efforts)
    read = trial_read(
        trial, Principal(user_id="dev-admin", role=Role.ADMIN), scored=False
    )
    assert read.reasoning_effort == PROVIDER_DEFAULT
    assert read.effective_reasoning_effort == (shown or DEFAULT_EFFORT_LABEL)


async def test_the_analyze_board_names_a_default_by_level_and_matches_on_the_request(
    session, users
) -> None:
    """The board prints `effort_label`; `effort`, its match key, is the request."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _ran(session, run, task, ("medium",))
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    [configuration] = stored.document["configurations"]
    assert configuration["effort"] == PROVIDER_DEFAULT
    assert configuration["effort_label"] == "medium"
