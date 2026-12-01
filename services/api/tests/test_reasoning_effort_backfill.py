"""Trials ingested before a CLI's default level was read get it from their logs."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmark_leaderboard_support import _launch
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _trial
from leaderboard_model_groups_support import _body, _group, _settings, _setup_row, _url

from ge_api.db.tables import Trial
from ge_api.services.analyze_parts import marks_of
from ge_api.services.analyze_stats import mark_default_effort_pages
from ge_api.services.effective_effort import observed_efforts
from ge_api.services.evaluation_config import (
    PROVIDER_DEFAULT,
    RETAINED_REASONING_EFFORTS_KEY,
    round_identity_digest,
)
from ge_api.services.reasoning_effort_backfill import (
    backfill_reasoning_efforts,
    logging_harnesses,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_api.testing import as_user, build_setup, stored_setup, worker_sessions

#: A Claude Code session as 2.1.309 writes it (trials b23ab15f, 86d7b362): the request
#: the CLI sent carries the level, and the assistant lines repeat it.
CLAUDE_SESSION: list[dict] = [
    {"type": "assistant", "effort": "medium", "perTurnEffort": "medium"},
    {"type": "api-request", "params": {"output_config": {"effort": "medium"}}},
]
#: The same session shape at another level, for a trial that adds one to its digest.
HIGH_SESSION: list[dict] = [
    {"type": "assistant", "effort": "high", "perTurnEffort": "high"},
    {"type": "api-request", "params": {"output_config": {"effort": "high"}}},
]
SESSION = "agent/sessions/projects/-app/e85b428f-958b-4f06-8e9d-d535bfea8f92.jsonl"


def _log(tmp_path: Path, trial: Trial, lines: list[dict] | None) -> Path:
    """The trial's run folder on this host, with a session log of *lines* when given."""
    trial_dir = tmp_path / "jobs" / str(trial.job_id) / trial.trial_name
    (trial_dir / "agent").mkdir(parents=True)
    if lines is not None:
        log = trial_dir / SESSION
        log.parent.mkdir(parents=True)
        log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return trial_dir


def _resolver(folders: dict[UUID, Path], tmp_path: Path):
    """The folders by trial; a trial with none has no retained files."""

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """The trial's artifacts on this host, if it kept any."""
        folder = folders.get(trial_id)
        if folder is None:
            return None
        return ResolvedTrialArtifacts(trial_id, folder, tmp_path, "claude-code")

    return resolve


async def _default(session, run, task, *, request=PROVIDER_DEFAULT, version="1.0.0"):
    """A Claude Code trial as ingest stores one (`results.py`), with no level kept."""
    _job, trial = await _trial(session, run, task)
    document = {
        **trial.evaluation_config,
        "harness": "claude-code",
        "harness_version": version,
        "model_name": "claude-haiku-5-5",
        "reasoning_effort": request,
    }
    trial.agent_name = "claude-code"
    trial.evaluation_config = document
    trial.evaluation_config_digest = round_identity_digest(document)
    await session.flush()
    return trial


async def test_the_backfill_stores_levels_only_on_default_trials(
    session, users, tmp_path
) -> None:
    """A default trial gets the level its log states and its digest a row; an explicit
    request, a trial whose logs state none and one with no files are told apart."""
    benchmark, tasks = await _benchmark(session, 4)
    run = await _launch(session, benchmark, tasks, tasks)
    found = await _default(session, run, tasks[0], version="1.0.0")
    silent = await _default(session, run, tasks[1], version="2.0.0")
    gone = await _default(session, run, tasks[2], version="3.0.0")
    asked = await _default(session, run, tasks[3], request="high")
    resolve = _resolver(
        {
            found.trial_id: _log(tmp_path / "a", found, CLAUDE_SESSION),
            silent.trial_id: _log(tmp_path / "b", silent, [{"type": "user"}]),
            asked.trial_id: _log(tmp_path / "c", asked, CLAUDE_SESSION),
        },
        tmp_path,
    )
    assert "claude-code" in logging_harnesses()

    preview = await backfill_reasoning_efforts(session, resolve, dry_run=True)
    assert [len(preview.found), len(preview.none_stated), len(preview.unreadable)] == [
        1,
        1,
        1,
    ]
    assert await observed_efforts(session, [found.evaluation_config_digest]) == {}
    assert RETAINED_REASONING_EFFORTS_KEY not in found.harbor_payload

    report = await backfill_reasoning_efforts(session, resolve)
    assert report.found == [found.trial_id] and report.page_exhausted
    assert report.none_stated == [silent.trial_id]
    assert report.unreadable == [gone.trial_id]
    for trial in (found, silent):
        await session.refresh(trial)
    assert found.harbor_payload[RETAINED_REASONING_EFFORTS_KEY] == ["medium"]
    assert silent.harbor_payload[RETAINED_REASONING_EFFORTS_KEY] == []
    assert RETAINED_REASONING_EFFORTS_KEY not in asked.harbor_payload
    assert await observed_efforts(session, [found.evaluation_config_digest]) == {
        found.evaluation_config_digest: ("medium",)
    }
    assert await observed_efforts(session, [silent.evaluation_config_digest]) == {}

    again = await backfill_reasoning_efforts(session, resolve)
    assert [again.considered, again.unreadable] == [1, [gone.trial_id]]


async def test_the_backfill_copies_levels_a_trial_already_holds(
    session, users, tmp_path
) -> None:
    """A trial ingest gave levels needs no log read; its digest still needs a row."""
    benchmark, tasks = await _benchmark(session, 1)
    run = await _launch(session, benchmark, tasks, tasks)
    kept = await _default(session, run, tasks[0])
    kept.harbor_payload = {
        **kept.harbor_payload,
        RETAINED_REASONING_EFFORTS_KEY: ["medium"],
    }
    await session.flush()
    digest = kept.evaluation_config_digest
    resolve = _resolver({}, tmp_path)

    preview = await backfill_reasoning_efforts(session, resolve, dry_run=True)
    assert preview.found == [kept.trial_id]
    assert await observed_efforts(session, [digest]) == {}

    report = await backfill_reasoning_efforts(session, resolve)
    assert report.found == [kept.trial_id] and report.unreadable == []
    assert await observed_efforts(session, [digest]) == {digest: ("medium",)}
    assert (await backfill_reasoning_efforts(session, resolve)).considered == 0


async def test_the_backfill_reads_logs_with_no_transaction_open(
    session, users, tmp_path
) -> None:
    """A slow artifact read holds no database connection."""
    benchmark, tasks = await _benchmark(session, 1)
    run = await _launch(session, benchmark, tasks, tasks)
    trial = await _default(session, run, tasks[0])
    inner = _resolver(
        {trial.trial_id: _log(tmp_path / "a", trial, CLAUDE_SESSION)}, tmp_path
    )
    open_during_read: list[bool] = []

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        """Note whether the session holds a transaction as a read starts."""
        open_during_read.append(session.in_transaction())
        return await inner(trial_id)

    await backfill_reasoning_efforts(session, resolve)

    assert open_during_read == [False]


@pytest.mark.parametrize("retained_first", [False, True], ids=["read", "retained"])
async def test_the_backfill_commits_each_row_before_it_locks_the_next_trial(
    engine, session, users, tmp_path, retained_first
) -> None:
    """Trials share a digest row, so a page that kept it while it waited for a later
    trial's lock could deadlock with a writer holding that trial; each row commits."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    trials = [await _default(session, run, task) for task in tasks]
    trials.sort(key=lambda trial: trial.trial_id)
    assert trials[0].evaluation_config_digest == trials[1].evaluation_config_digest
    if retained_first:
        # The first row already holds its levels, so only its digest row is written.
        trials[0].harbor_payload = {
            **trials[0].harbor_payload,
            RETAINED_REASONING_EFFORTS_KEY: ["medium"],
        }
        await session.flush()
    # The second trial adds a level, so it writes the shared digest row too.
    sessions = [CLAUDE_SESSION, HIGH_SESSION]
    resolve = _resolver(
        {
            t.trial_id: _log(tmp_path / str(i), t, sessions[i])
            for i, t in enumerate(trials)
        },
        tmp_path,
    )
    events: list[str] = []

    def statement(conn, cursor, text, *_) -> None:
        """Keep each statement that writes either row, in the order it was sent."""
        if text.startswith("UPDATE trials "):
            events.append("trial")
        elif text.startswith("INSERT INTO configuration_observed_efforts "):
            events.append("digest")

    def commit(_session) -> None:
        """Keep each commit of the page's session."""
        events.append("commit")

    sa.event.listen(engine.sync_engine, "before_cursor_execute", statement)
    sa.event.listen(session.sync_session, "after_commit", commit)
    try:
        await backfill_reasoning_efforts(session, resolve)
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", statement)
        sa.event.remove(session.sync_session, "after_commit", commit)

    assert events.count("trial") == (1 if retained_first else 2)
    digests = [at for at, event in enumerate(events) if event == "digest"]
    assert len(digests) == 2
    assert all(events[at + 1 : at + 2] == ["commit"] for at in digests)


async def test_the_backfill_resumes_after_a_trial_and_stops_at_a_limit(
    session, users, tmp_path
) -> None:
    """`--after` and `--limit` page the run; `page_exhausted` says if more is left."""
    benchmark, tasks = await _benchmark(session, 3)
    run = await _launch(session, benchmark, tasks, tasks)
    trials = [await _default(session, run, task) for task in tasks]
    ordered = sorted(trials, key=lambda trial: trial.trial_id)
    resolve = _resolver(
        {
            t.trial_id: _log(tmp_path / str(i), t, CLAUDE_SESSION)
            for i, t in enumerate(trials)
        },
        tmp_path,
    )
    first = await backfill_reasoning_efforts(session, resolve, limit=2)
    assert first.considered == 2 and not first.page_exhausted
    assert first.last_trial_id == ordered[1].trial_id
    rest = await backfill_reasoning_efforts(session, resolve, after=first.last_trial_id)
    assert rest.found == [ordered[2].trial_id] and rest.page_exhausted


async def _built(client, session, request):
    """A benchmark whose trials sent *request* and whose model setup page is built."""
    benchmark, tasks = await _benchmark(session, 2)
    run = await _launch(session, benchmark, tasks, tasks)
    for task in tasks:
        await _default(session, run, task, request=request)
    url = _url(benchmark)
    group = _group(reasoning_effort=request)
    saved = await client.put(
        f"{url}/settings",
        headers=as_user(OWNER),
        json=_body(await _settings(client, url), [group]),
    )
    assert saved.status_code == 200, saved.text
    setup = await _setup_row(session, benchmark)
    await build_setup(session, setup)
    return await stored_setup(session, setup)


async def test_default_pages_are_marked_for_a_rebuild_and_explicit_ones_are_not(
    client, session, users
) -> None:
    """The marker selects a stored page whose rows left the effort to the CLI."""
    default = await _built(client, session, PROVIDER_DEFAULT)
    explicit = await _built(client, session, "high")
    assert await mark_default_effort_pages(worker_sessions(session)) >= 1
    marks = await marks_of(session, [default.board_id, explicit.board_id])
    assert default.board_id in marks and explicit.board_id not in marks


@pytest.mark.parametrize("harness", ["opencode", "pi", "antigravity-cli"])
def test_a_harness_without_log_fields_is_never_selected(harness) -> None:
    """Only registry rows naming effort log fields are read."""
    assert harness not in logging_harnesses()
