"""The trial page read answers each on-load read exactly as its own route does."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from test_task_tree_api import _published_task
from test_trial_artifacts_api import ADMIN, RUNNER, STRANGER, _run, _task

from ge_api.db.tables import (
    DisplayProjectionJob,
    JobProviderPhase,
    JobSubmission,
    TrialReward,
)
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.services import trial_display
from ge_api.services.run_outputs import LOCAL_SHIP_PHASE
from ge_api.testing import SuiteSession, as_user
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.scrubber import Scrubber

#: A first step longer than one chunk page, so the viewer reads a second page first.
FIRST_STEP_TEXT = "x" * (9 * 128 * 1024)


async def _prepared_trial(session, tmp_path, monkeypatch, *, visibility, name):
    """A finished, scored run with a prepared trajectory, as production writes it."""
    task = await _task(session, name=name, visibility=visibility)
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=0.75,
            status="scored",
            kind=None,
        )
    )
    root = Path(trial.trial_uri.removeprefix("file://"))
    document = {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "antigravity-cli"},
        "steps": [
            {"step_id": 0, "source": "user", "message": FIRST_STEP_TEXT},
            *(
                {"step_id": i, "source": "agent", "message": f"m{i}"}
                for i in range(1, 21)
            ),
        ],
    }
    (root / "agent/trajectory.json").write_text(json.dumps(document))
    await session.flush()
    monkeypatch.setattr(session, "close", AsyncMock())
    monkeypatch.setattr(
        trial_display,
        "credential_scrubber",
        AsyncMock(return_value=(Scrubber(), "fingerprint")),
    )
    await trial_display.save_trial_display(session, trial.trial_id, object())
    return trial


async def _answer(client, route: str, user: str, **params) -> dict:
    """One route's answer as the page read carries it: its status and JSON body."""
    response = await client.get(route, params=params, headers=as_user(user))
    return {"status": response.status_code, "body": response.json()}


async def _route_answers(client, trial, user: str) -> dict:
    """Each on-load read, made through its own route."""
    base = f"/trials/{trial.trial_id}"
    answers = {
        "detail": await _answer(client, base, user),
        "rewards": await _answer(client, f"{base}/rewards", user),
        "gradings": await _answer(client, f"{base}/gradings", user),
        "human_review": await _answer(client, f"{base}/human-review", user),
        "analysis": await _answer(client, f"{base}/analysis", user),
        "artifacts": await _answer(client, f"{base}/artifacts", user),
        "grading_details": await _answer(client, f"{base}/grading-details", user),
        "display": await _answer(client, f"{base}/display", user),
        "job": await _answer(client, f"/jobs/{trial.job_id}", user),
        "task_toml": await _answer(
            client, f"/tasks/{trial.task_id}/file", user, path="task.toml"
        ),
    }
    revision = answers["display"]["body"]["revision"]
    first = await _answer(client, f"{base}/display/chunks", user, revision=revision)
    second = await _answer(
        client,
        f"{base}/display/chunks",
        user,
        revision=revision,
        offset=first["body"]["next_offset"],
    )
    answers["chunks"] = {"status": 200, "body": [first["body"], second["body"]]}
    return answers


async def test_page_parts_match_each_route_for_the_owner_a_reader_and_an_admin(
    client, session, users, tmp_path, monkeypatch
):
    """Every part equals its route's own answer, field for field, for each viewer."""
    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.BENCHMARK, name="page"
    )
    for user in (RUNNER, STRANGER, ADMIN):
        page = await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(user))
        assert page.status_code == 200, page.text
        parts = page.json()["parts"]
        expected = await _route_answers(client, trial, user)
        assert set(parts) == set(expected), user
        for name, answer in expected.items():
            assert parts[name] == answer, (user, name)
    redacted = (
        await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(STRANGER))
    ).json()
    assert redacted["parts"]["detail"]["body"]["redacted"] is True


async def test_page_carries_chunk_pages_until_one_completes_a_step(
    client, session, users, tmp_path, monkeypatch
):
    """A first step split past one page brings the next; later pages stay unread."""
    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="steps"
    )
    page = await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(RUNNER))
    pages = page.json()["parts"]["chunks"]["body"]
    assert [len(body["chunks"]) for body in pages] == [8, 8]
    last = pages[-1]["chunks"]
    assert any(c["part_index"] == c["part_count"] - 1 for c in last)
    assert pages[-1]["next_offset"] is not None


async def test_an_intent_read_carries_no_chunk_pages(
    client, session, users, tmp_path, monkeypatch
):
    """Link hover asks `chunks=false`: every other part, and no transcript pages."""
    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="hover"
    )
    url = f"/trials/{trial.trial_id}/page"
    full = (await client.get(url, headers=as_user(RUNNER))).json()["parts"]
    hover = await client.get(url, params={"chunks": "false"}, headers=as_user(RUNNER))
    assert hover.status_code == 200, hover.text
    parts = hover.json()["parts"]
    assert "chunks" in full
    assert parts == {name: part for name, part in full.items() if name != "chunks"}


async def test_the_page_groups_split_the_whole_read(
    client, session, users, tmp_path, monkeypatch
):
    """Each group answers its own parts as the whole read does; together they are the
    whole read but its transcript pages, which the viewer reads."""
    from ge_api.routers.trials import TRIAL_PAGE_GROUPS

    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="groups"
    )
    url = f"/trials/{trial.trial_id}/page"
    full = (await client.get(url, headers=as_user(RUNNER))).json()["parts"]
    union: dict[str, object] = {}
    for group, members in TRIAL_PAGE_GROUPS.items():
        answer = await client.get(url, params={"group": group}, headers=as_user(RUNNER))
        assert answer.status_code == 200, (group, answer.text)
        parts = answer.json()["parts"]
        for name in parts:
            member = "regrade" if name.startswith("regrade_") else name
            assert member in members, (group, name)
        assert not set(parts) & set(union), group
        union.update(parts)
    assert union == {name: part for name, part in full.items() if name != "chunks"}


async def test_an_unknown_page_group_is_refused(
    client, session, users, tmp_path, monkeypatch
):
    """A group name the registry does not hold is a 422, never the whole read."""
    trial = await _prepared_trial(
        session,
        tmp_path,
        monkeypatch,
        visibility=TaskVisibility.PRIVATE,
        name="nogroup",
    )
    answer = await client.get(
        f"/trials/{trial.trial_id}/page",
        params={"group": "all"},
        headers=as_user(RUNNER),
    )
    assert answer.status_code == 422


def test_the_web_reads_every_page_group():
    """The web fires one request per registry group, named in `trial-page.ts`."""
    import re
    from pathlib import Path

    from ge_api.routers.trials import TRIAL_PAGE_GROUPS

    source = (
        Path(__file__).resolve().parents[3] / "web/src/data/trial-page.ts"
    ).read_text()
    names = re.search(r"TRIAL_PAGE_GROUPS = \[([^\]]*)\]", source)
    assert names is not None
    assert re.findall(r'"([a-z_]+)"', names.group(1)) == list(TRIAL_PAGE_GROUPS)


async def test_a_private_trial_page_stays_private(
    client, session, users, tmp_path, monkeypatch
):
    """A reader who cannot open the trial gets the trial route's 404, and no parts."""
    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="hidden"
    )
    detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(STRANGER))
    page = await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(STRANGER))
    assert detail.status_code == page.status_code == 404
    assert "parts" not in page.json()
    for group in ("identity", "verifier", "run"):
        grouped = await client.get(
            f"/trials/{trial.trial_id}/page",
            params={"group": group},
            headers=as_user(STRANGER),
        )
        assert grouped.status_code == 404, group
        assert "parts" not in grouped.json(), group


async def test_a_failing_part_fails_alone(
    client, session, users, tmp_path, monkeypatch
):
    """One part's storage failure answers 500 for that part; the others still load."""
    from ge_api.routers import trials as trials_router

    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="broke"
    )

    async def unreachable(*args, **kwargs):
        """Fail the way an unreachable artifact bucket does."""
        raise RuntimeError("artifact bucket unreachable")

    monkeypatch.setattr(trials_router, "list_trial_artifacts", unreachable)
    page = await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(RUNNER))
    assert page.status_code == 200, page.text
    parts = page.json()["parts"]
    assert parts["artifacts"]["status"] == 500
    assert {parts[name]["status"] for name in ("detail", "rewards", "display")} == {200}


async def test_a_cold_transcript_keeps_its_queued_preparation(
    client, session, users, bundle_storage, tmp_path, monkeypatch
):
    """The task file part closes the session, and a production close rolls back; the
    preparation the display part queued is committed before that close."""
    task = await _published_task(
        session,
        bundle_storage,
        tmp_path,
        contributor_id=RUNNER,
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        name="cold",
    )
    trial = await _run(session, tmp_path, task=task)
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    # No preparation is queued yet, as for a stale display whose last run finished.
    await session.execute(
        sa.delete(DisplayProjectionJob).where(DisplayProjectionJob.trial_id == trial_id)
    )
    await session.flush()
    events: list[str] = []
    enqueue = trial_display.enqueue_display

    async def recorded_enqueue(*args, **kwargs):
        """Note each preparation the display part queues."""
        events.append("enqueue")
        return await enqueue(*args, **kwargs)

    async def recorded_commit(self):
        """Note each commit the route makes."""
        events.append("commit")
        await self._session.commit()

    async def recorded_close(self):
        """Note the close that would roll back uncommitted work in production."""
        events.append("close")

    monkeypatch.setattr(trial_display, "enqueue_display", recorded_enqueue)
    monkeypatch.setattr(SuiteSession, "commit", recorded_commit, raising=False)
    monkeypatch.setattr(SuiteSession, "close", recorded_close)

    page = await client.get(f"/trials/{trial_id}/page", headers=as_user(RUNNER))

    assert page.json()["parts"]["task_toml"]["status"] == 200
    assert page.json()["parts"]["display"]["body"]["state"] == "pending"
    assert "enqueue" in events and "close" in events, events
    closing = events.index("close")
    assert "commit" in events[events.index("enqueue") : closing], events


async def test_an_answer_that_fails_its_route_model_fails_alone(
    client, session, users, tmp_path, monkeypatch
):
    """A handler value its response model refuses answers 500 for that part only."""
    from ge_api.routers import trials as trials_router

    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="bad"
    )

    async def malformed(*args, **kwargs):
        """Return rows the rewards model cannot read."""
        return [{"unexpected": True}]

    monkeypatch.setattr(trials_router, "get_trial_rewards", malformed)
    page = await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(RUNNER))
    assert page.status_code == 200, page.text
    parts = page.json()["parts"]
    assert parts["rewards"]["status"] == 500
    assert parts["detail"]["status"] == parts["display"]["status"] == 200


async def test_page_carries_the_counted_regrades_reads(
    client, session, users, tmp_path, monkeypatch
):
    """The verifier shows a counted regrade's grading, so its detail, rewards and
    grading details arrive with the page, each equal to its own route."""
    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="rg"
    )
    regraded = await _run(
        session, tmp_path, task=await _task_of(session, trial), trial_name="rg__2"
    )
    job = await session.get(JobSubmission, regraded.job_id)
    job.retry_of_trial_id = trial.trial_id
    job.grading_purpose = REPLACE_GRADING
    regraded.finished_at = datetime.now(UTC)
    session.add(
        TrialReward(
            trial_id=regraded.trial_id,
            dimension="reward",
            value=0.25,
            status="scored",
            kind=None,
        )
    )
    await session.flush()

    page = await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(RUNNER))
    parts = page.json()["parts"]

    assert parts["detail"]["body"]["grading_retry_trial_id"] == str(regraded.trial_id)
    base = f"/trials/{regraded.trial_id}"
    assert parts["regrade_detail"] == await _answer(client, base, RUNNER)
    assert parts["regrade_rewards"] == await _answer(client, f"{base}/rewards", RUNNER)
    assert parts["regrade_grading_details"] == await _answer(
        client, f"{base}/grading-details", RUNNER
    )
    verifier = await client.get(
        f"/trials/{trial.trial_id}/page",
        params={"group": "verifier"},
        headers=as_user(RUNNER),
    )
    for name in ("regrade_detail", "regrade_rewards", "regrade_grading_details"):
        assert verifier.json()["parts"][name] == parts[name], name


async def _task_of(session, trial):
    """The task row a trial ran."""
    from ge_api.db.tables import Task

    return await session.get(Task, trial.task_id)


async def test_a_database_failure_fails_the_whole_page(
    client, session, users, tmp_path, monkeypatch
):
    """A database error in one part fails the read, so no partial page is served as a
    snapshot; only non-database failures are contained to their part."""
    from ge_api.routers import trials as trials_router

    trial = await _prepared_trial(
        session, tmp_path, monkeypatch, visibility=TaskVisibility.PRIVATE, name="dberr"
    )

    async def lost_connection(*args, **kwargs):
        """Fail the way a dropped database connection does."""
        raise sa.exc.SQLAlchemyError("injected database failure")

    monkeypatch.setattr(trials_router, "list_trial_artifacts", lost_connection)
    with pytest.raises(sa.exc.SQLAlchemyError, match="injected database failure"):
        await client.get(f"/trials/{trial.trial_id}/page", headers=as_user(RUNNER))


async def _stored_trial_with_regrade(session, tmp_path, store):
    """An owner's finished trial whose run tree, task bundle and rubric companion are
    in object storage, with a counted regrade and no prepared display yet."""
    import os

    task = await _task(session, name="stored", visibility=TaskVisibility.PRIVATE)
    bundle = tmp_path / "stored-bundle"
    companion = bundle / "steps" / "research" / "tests" / "grading_config.json"
    companion.parent.mkdir(parents=True)
    companion.write_text(
        json.dumps({"verifiers": [{"verifier_id": "city", "verifier_values": {}}]})
    )
    (bundle / "task.toml").write_text(
        'version = "1.0"\n\n[verifier]\ntimeout_sec = 60\n'
    )
    task.archive_digest = (await store.put_dir_layered(bundle)).digest
    trial = await _run(session, tmp_path, task=task, trial_name="stored__1")
    trial.finished_at = datetime.now(UTC)
    trial.harbor_payload = {"agent_result": {"n_input_tokens": 1}}
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="reward",
            value=0.75,
            status="scored",
            kind=None,
        )
    )
    job = await session.get(JobSubmission, trial.job_id)
    source = Path(job.output_dir) / trial.trial_name
    report = source / "steps" / "research" / "verifier" / "grade_details.json"
    report.parent.mkdir(parents=True)
    report.write_text(
        json.dumps(
            {
                "verifier_results": [
                    {"verifier_id": "city", "score": 1, "status": "ok"}
                ],
                "scoring_results": {"final_score": 1},
            }
        )
    )
    report.chmod(0o600)
    snapshot = tmp_path / "stored-snapshot"
    snapshot.mkdir()
    (snapshot / "harbor.log").write_text("retained importer log\n")
    os.rename(source, snapshot / trial.trial_name)
    stored = await store.put_dir_layered(snapshot)
    job.output_dir = f"/other-host/cli-cache/{stored.digest.replace(':', '-')}"
    # A worker-local lane regrades from the tree it shipped, so the owner's detail
    # reads its regrade choices.
    session.add(
        JobProviderPhase(
            job_id=job.job_id,
            phase=LOCAL_SHIP_PHASE,
            provider="docker",
            external_job_name=str(job.job_id),
            output_digest=stored.digest,
        )
    )
    regraded = await _run(session, tmp_path, task=task, trial_name="stored__2")
    regrade_job = await session.get(JobSubmission, regraded.job_id)
    regrade_job.retry_of_trial_id = trial.trial_id
    regrade_job.grading_purpose = REPLACE_GRADING
    regraded.finished_at = datetime.now(UTC)
    session.add(
        TrialReward(
            trial_id=regraded.trial_id,
            dimension="reward",
            value=0.25,
            status="scored",
            kind=None,
        )
    )
    await session.flush()
    return trial, regraded


#: Groups whose parts wait on storage, and those that never do.
_STORAGE_GROUPS = {None, "identity", "transcript", "verifier"}


@pytest.mark.parametrize(
    "group", [None, "identity", "transcript", "verifier", "run", "evaluation"]
)
async def test_page_reads_hold_no_connection_while_storage_reads(
    client, session, users, tmp_path, api_app, monkeypatch, group
):
    """Every part that waits on storage has released its pooled connection first, and
    the queries after it reconnect: each part still equals its own route's answer."""
    import asyncio
    import time

    trial, regraded = await _stored_trial_with_regrade(
        session, tmp_path, api_app.state.services.storage
    )
    # Writing the trial queued its preparation; drop it so the page read queues one.
    queued_for_trial = (
        sa.select(sa.func.count())
        .select_from(DisplayProjectionJob)
        .where(DisplayProjectionJob.trial_id == trial.trial_id)
    )
    await session.execute(
        sa.delete(DisplayProjectionJob).where(
            DisplayProjectionJob.trial_id == trial.trial_id
        )
    )
    # A real close detaches every object and rolls back what is not committed; the
    # suite's shared session only keeps what the test wrote, so that is committed.
    await session.commit()
    session.expunge_all()
    assert await session.scalar(queued_for_trial) == 0
    events: list[tuple[str, float]] = []
    waits: list[tuple[float, float]] = []
    callers: list[str] = []

    def caller() -> str:
        """The application frames that asked for this storage read."""
        import traceback

        return " < ".join(
            f"{frame.name}:{frame.lineno}"
            for frame in reversed(traceback.extract_stack())
            if "/ge_api/" in frame.filename or "/ge_core/" in frame.filename
        )

    async def released(self):
        """Close as production does: detach every object, roll back, then release."""
        self._session.expunge_all()
        await self._session.rollback()
        events.append(("release", time.monotonic()))

    def statement(*_args) -> None:
        """Record one statement on the session's connection."""
        events.append(("statement", time.monotonic()))

    def slow(read):
        """Wrap one storage read in a fixed wait the test can find."""
        if asyncio.iscoroutinefunction(read):

            async def waited(*args, **kwargs):
                """Wait on the store, then read."""
                start = time.monotonic()
                await asyncio.sleep(0.02)
                waits.append((start, time.monotonic()))
                callers.append(caller())
                return await read(*args, **kwargs)

            return waited

        def blocked(*args, **kwargs):
            """Wait on the store in this thread, then read."""
            start = time.monotonic()
            time.sleep(0.02)
            waits.append((start, time.monotonic()))
            callers.append(caller())
            return read(*args, **kwargs)

        return blocked

    monkeypatch.setattr(SuiteSession, "close", released)
    for store in (api_app.state.services.storage, api_app.state.artifact_storage):
        for name in ("get_prefix", "exists", "stat", "open_reader", "read_range"):
            monkeypatch.setattr(store, name, slow(getattr(store, name)))
    engine = session.bind.engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", statement)
    try:
        page = await client.get(
            f"/trials/{trial.trial_id}/page",
            params={} if group is None else {"group": group},
            headers=as_user(RUNNER),
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", statement)
    assert page.status_code == 200, page.text
    held: list[tuple[float, float]] = []
    opened = None
    for kind, at in [*events, ("release", time.monotonic())]:
        if kind == "statement" and opened is None:
            opened = at
        elif kind == "release" and opened is not None:
            held.append((opened, at))
            opened = None
    overlapping = [
        who
        for (start, end), who in zip(waits, callers, strict=True)
        if any(min(end, until) > max(start, since) for since, until in held)
    ]
    assert bool(waits) is (group in _STORAGE_GROUPS), len(waits)
    assert overlapping == [], "\n".join(overlapping)

    if group in (None, "transcript"):
        # The display read queued a preparation, and the closes after it kept it.
        assert await session.scalar(queued_for_trial) == 1

    base, again = f"/trials/{trial.trial_id}", f"/trials/{regraded.trial_id}"
    routes = {
        "detail": (base, {}),
        "rewards": (f"{base}/rewards", {}),
        "gradings": (f"{base}/gradings", {}),
        "human_review": (f"{base}/human-review", {}),
        "analysis": (f"{base}/analysis", {}),
        "artifacts": (f"{base}/artifacts", {}),
        "grading_details": (f"{base}/grading-details", {}),
        "display": (f"{base}/display", {}),
        "job": (f"/jobs/{trial.job_id}", {}),
        "task_toml": (f"/tasks/{trial.task_id}/file", {"path": "task.toml"}),
        "regrade_detail": (again, {}),
        "regrade_rewards": (f"{again}/rewards", {}),
        "regrade_grading_details": (f"{again}/grading-details", {}),
    }
    parts = page.json()["parts"]
    for name, part in parts.items():
        route, params = routes[name]
        assert part == await _answer(client, route, RUNNER, **params), name
