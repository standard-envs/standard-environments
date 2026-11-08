"""Analyses of a run group or chosen jobs: published, listed and read only by whoever
may read the runs they name."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_dataset_reads_api import two_publications  # noqa: F401 (fixture)

from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    AnalysisJob,
    CustomBenchmark,
    JobSubmission,
    RunGroup,
)
from ge_api.services.analyses import MAX_ANALYSIS_JOBS
from ge_api.testing import as_user, recorded_disk_writes, worker_sessions
from ge_core.ports.runner import RunStatus

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
DIGEST = "sha256:" + "c" * 64
GZIP = {"content-type": "application/gzip"}


def _report(root: Path) -> bytes:
    """A packed report as run-analysis writes one: a summary and one group section."""
    from ge_api.services.bundles import archive_dir

    (root / "sections" / "planning").mkdir(parents=True)
    (root / "SUMMARY.md").write_text("# Run analysis: master summary\n")
    (root / "results.csv").write_text("task,outcome\nge-x766,failed\n")
    (root / "sections" / "planning" / "summary.md").write_text("# Planning\n")
    return archive_dir(root)


async def _custom_run_group(session, owner: str) -> RunGroup:
    """A run group over *owner*'s private custom benchmark, as My tasks launches."""
    benchmark = CustomBenchmark(
        owner_id=owner,
        name=f"mine-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    group = RunGroup(
        custom_benchmark_id=benchmark.benchmark_id,
        dataset_manifest_digest=DIGEST,
        submitted_by=owner,
        idempotency_key=f"key-{uuid4()}",
        request_digest=DIGEST,
        task_set_digest=DIGEST,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=1,
        environment="docker",
    )
    session.add(group)
    await session.flush()
    await session.commit()
    return group


async def _job(session, owner: str) -> JobSubmission:
    """A finished run *owner* submitted, standing for one task's run."""
    job = JobSubmission(
        harbor_job_config={}, submitted_by=owner, status=RunStatus.SUCCEEDED
    )
    session.add(job)
    await session.flush()
    await session.commit()
    return job


async def test_a_run_group_analysis_is_its_owners_alone(
    client, session, users, tmp_path: Path
) -> None:
    """The owner publishes, lists and reads it; anyone else gets the 404 the run
    group gives them, and nothing is written to disk."""
    group = await _custom_run_group(session, OWNER)
    report = _report(tmp_path / "r")

    with recorded_disk_writes(tmp_path / "blobs") as writes:
        published = await client.post(
            f"/analyses?group_id={group.group_id}&producer=run-analysis",
            content=report,
            headers={**as_user(OWNER), **GZIP},
        )

    assert published.status_code == 201, published.text
    assert writes == []
    body = published.json()
    assert (body["target_kind"], body["group_id"]) == ("run_group", str(group.group_id))
    assert body["round_id"] is None and body["stale"] is False
    url = f"/analyses/{body['analysis_id']}"
    detail = (await client.get(url, headers=as_user(OWNER))).json()
    assert detail["custom_benchmark_id"] == str(group.custom_benchmark_id)
    assert detail["dataset_id"] is None
    listed = await client.get(
        f"/analyses?group_id={group.group_id}", headers=as_user(OWNER)
    )
    assert [a["analysis_id"] for a in listed.json()] == [body["analysis_id"]]
    for path in (
        url,
        f"{url}/files/content?path=SUMMARY.md",
        f"/round-analyses/{body['analysis_id']}",
    ):
        assert (await client.get(path, headers=as_user(STRANGER))).status_code == 404
    other_list = await client.get(
        f"/analyses?group_id={group.group_id}", headers=as_user(STRANGER)
    )
    assert other_list.status_code == 404
    refused = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=_report(tmp_path / "s"),
        headers={**as_user(STRANGER), **GZIP},
    )
    assert refused.status_code == 404
    assert len((await session.scalars(sa.select(Analysis))).all()) == 1


async def test_an_uploaded_report_stays_a_report(
    client, api_app, session, users, tmp_path: Path, monkeypatch
) -> None:
    """Anyone who reads a target may post to it, so an upload keeps no rows."""
    monkeypatch.setattr(
        api_app.state, "sessionmaker", worker_sessions(session), raising=False
    )
    group = await _custom_run_group(session, OWNER)
    published = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )

    assert published.status_code == 201, published.text
    names = await session.scalars(sa.select(AnalysisAttempt.task_name))
    assert names.all() == []


async def test_a_jobs_analysis_names_its_jobs_and_is_found_from_any_of_them(
    client, session, users, tmp_path: Path
) -> None:
    """A My-tasks selection publishes one report over several jobs; each job lists
    it, and a stranger reads none of it."""
    first, second = await _job(session, OWNER), await _job(session, OWNER)
    query = f"job_id={first.job_id}&job_id={second.job_id}&job_id={first.job_id}"

    published = await client.post(
        f"/analyses?{query}&producer=run-analysis",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )

    assert published.status_code == 201, published.text
    body = published.json()
    assert body["target_kind"] == "jobs"
    assert sorted(body["job_ids"]) == sorted([str(first.job_id), str(second.job_id)])
    by_one = await client.get(
        f"/analyses?job_id={second.job_id}", headers=as_user(OWNER)
    )
    assert [a["analysis_id"] for a in by_one.json()] == [body["analysis_id"]]
    stranger = await client.get(
        f"/analyses/{body['analysis_id']}", headers=as_user(STRANGER)
    )
    assert stranger.status_code == 404


async def test_a_jobs_analysis_naming_anyone_elses_job_records_nothing(
    client, session, users, tmp_path: Path
) -> None:
    """One job the caller did not submit refuses the whole upload as a 404."""
    mine, theirs = await _job(session, OWNER), await _job(session, STRANGER)

    refused = await client.post(
        f"/analyses?job_id={mine.job_id}&job_id={theirs.job_id}&producer=run-analysis",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )

    assert refused.status_code == 404, refused.text
    assert (await session.scalars(sa.select(AnalysisJob))).all() == []


async def test_an_upload_names_exactly_one_target(
    client, session, users, tmp_path: Path
) -> None:
    """No target, or a run group and a job together, is refused before the body."""
    group = await _custom_run_group(session, OWNER)
    job = await _job(session, OWNER)
    headers = {**as_user(OWNER), **GZIP}

    none = await client.post(
        "/analyses?producer=run-analysis", content=b"x", headers=headers
    )
    both = await client.post(
        f"/analyses?group_id={group.group_id}&job_id={job.job_id}&producer=p",
        content=b"x",
        headers=headers,
    )

    assert none.status_code == 422 and both.status_code == 422
    assert "exactly one" in both.json()["detail"]


async def test_the_database_refuses_a_target_that_does_not_match_its_kind(
    session, users
) -> None:
    """A run-group row without its group, or with a round revision, never lands."""
    group = await _custom_run_group(session, OWNER)
    for values in (
        {"target_kind": "run_group"},
        {"target_kind": "jobs", "group_id": group.group_id},
        {"target_kind": "run_group", "group_id": group.group_id, "round_revision": 1},
    ):
        savepoint = await session.begin_nested()
        session.add(
            Analysis(
                manifest_digest=DIGEST,
                file_count=1,
                unpacked_bytes=1,
                producer="p",
                **values,
            )
        )
        try:
            await session.flush()
        except sa.exc.IntegrityError:
            await savepoint.rollback()
            continue
        await savepoint.rollback()
        raise AssertionError(f"accepted {values}")


async def test_analysis_reads_are_private_to_shared_caches(
    client, session, users, tmp_path: Path
) -> None:
    """Review (ge-analyze layer 1): one URL answers each user differently, so every
    /analyses read is marked private like /round-analyses."""
    group = await _custom_run_group(session, OWNER)
    published = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )
    url = f"/analyses/{published.json()['analysis_id']}"

    for path in (
        url,
        f"{url}/files/content?path=SUMMARY.md",
        f"/analyses?group_id={group.group_id}",
    ):
        response = await client.get(path, headers=as_user(OWNER))
        assert "private" in response.headers.get("cache-control", ""), path


def test_every_operation_has_its_own_id(api_app) -> None:
    """Review (ge-analyze layer 1): the /round-analyses aliases share handlers with
    /analyses, and a duplicate operationId breaks generated clients."""
    ids = [
        operation["operationId"]
        for path in api_app.openapi()["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert len(ids) == len(set(ids))


async def test_listing_analyses_takes_a_fixed_number_of_queries(
    client, session, users, tmp_path: Path
) -> None:
    """Review (ge-analyze layer 1): the list read each row's jobs, round and access one
    query at a time; five analyses must cost what one does."""
    from sqlalchemy import event

    jobs = [(await _job(session, OWNER)).job_id for _ in range(5)]
    for number, job_id in enumerate(jobs):
        await client.post(
            f"/analyses?job_id={job_id}&job_id={jobs[0]}&producer=p",
            content=_report(tmp_path / f"r{number}"),
            headers={**as_user(OWNER), **GZIP},
        )
    connection = (await session.connection()).sync_connection

    async def statements_for(job_id) -> tuple[int, int]:  # noqa: ANN001
        """(analyses listed, statements issued) for one job's list."""
        seen: list[str] = []

        def count(conn, cursor, statement, *args) -> None:  # noqa: ANN001
            """Record each statement the list issues."""
            seen.append(statement)

        event.listen(connection, "before_cursor_execute", count)
        try:
            listed = await client.get(
                f"/analyses?job_id={job_id}", headers=as_user(OWNER)
            )
        finally:
            event.remove(connection, "before_cursor_execute", count)
        return len(listed.json()), len(seen)

    five, one = await statements_for(jobs[0]), await statements_for(jobs[1])

    assert (five[0], one[0]) == (5, 1)
    assert five[1] == one[1]


async def test_a_page_of_job_analyses_skips_unreadable_rows_before_its_limit(
    client, session, users, tmp_path: Path
) -> None:
    """gitar (PR 814): an admin's analysis over two users' jobs is filtered before the
    limit, so the owner's page still holds `limit` analyses they can read."""
    mine, theirs = (
        (await _job(session, OWNER)).job_id,
        (await _job(session, STRANGER)).job_id,
    )
    await client.post(
        f"/analyses?job_id={mine}&producer=p",
        content=_report(tmp_path / "own"),
        headers={**as_user(OWNER), **GZIP},
    )
    admin = await client.post(
        f"/analyses?job_id={mine}&job_id={theirs}&producer=p",
        content=_report(tmp_path / "admin"),
        headers={**as_user("dev-admin"), **GZIP},
    )
    assert admin.status_code == 201, admin.text
    await session.execute(
        sa.update(Analysis)
        .where(Analysis.analysis_id == UUID(admin.json()["analysis_id"]))
        .values(created_at=sa.func.now() + sa.text("interval '1 minute'"))
    )
    await session.commit()

    page = await client.get(f"/analyses?job_id={mine}&limit=1", headers=as_user(OWNER))

    assert page.status_code == 200
    assert [row["job_ids"] for row in page.json()] == [[str(mine)]]
    # The admin who may read both jobs lists and opens the mixed-owner analysis.
    admin_id = admin.json()["analysis_id"]
    listed = await client.get(
        f"/analyses?job_id={mine}&limit=1", headers=as_user("dev-admin")
    )
    assert [row["analysis_id"] for row in listed.json()] == [admin_id]
    opened = await client.get(f"/analyses/{admin_id}", headers=as_user("dev-admin"))
    assert opened.status_code == 200, opened.text
    assert (
        await client.get(f"/analyses/{admin_id}", headers=as_user(OWNER))
    ).status_code == 404


def test_the_round_routes_keep_their_operation_ids(api_app) -> None:
    """Codex (PR 814): clients generated from main call these methods by name."""
    operations = {
        (method.upper(), path): operation["operationId"]
        for path, item in api_app.openapi()["paths"].items()
        for method, operation in item.items()
    }

    assert {key: operations[key] for key in ROUND_OPERATIONS} == ROUND_OPERATIONS


#: The round routes' operation ids as main published them before /analyses.
ROUND_OPERATIONS = {
    ("GET", "/rounds/{round_id}/analyses"): "listAnalyses",
    ("POST", "/rounds/{round_id}/analyses"): "publishRoundAnalysis",
    ("GET", "/round-analyses/{analysis_id}"): "readRoundAnalysis",
    ("GET", "/round-analyses/{analysis_id}/files/content"): "readRoundAnalysisFile",
}


def test_the_target_kinds_are_stated_once() -> None:
    """Review (PR 814): the table and the wire schema share one target-kind enum."""
    from ge_api.analysis_targets import AnalysisTarget
    from ge_api.db.tables import AnalysisTarget as TableTarget
    from ge_api.schemas import AnalysisRead

    assert TableTarget is AnalysisTarget
    assert AnalysisRead.model_fields["target_kind"].annotation is AnalysisTarget


def test_the_target_check_names_every_target_kind() -> None:
    """Codex (PR 814): the database check is built from `AnalysisTarget`, so a new
    kind cannot be accepted by the API and refused by the table."""
    from ge_api.analysis_targets import AnalysisTarget

    check = next(
        constraint
        for constraint in Analysis.__table__.constraints
        if str(constraint.name).endswith("target_kind_known")
    )
    text = str(check.sqltext)  # type: ignore[attr-defined]

    assert all(f"'{kind.value}'" in text for kind in AnalysisTarget)


def test_a_jobs_target_holds_at_most_200_distinct_jobs() -> None:
    """CI review (PR 814): 200 distinct jobs (repeats folded) are one target; 201 are
    refused before any lookup."""
    from ge_api.services.analyses import (
        MAX_ANALYSIS_JOBS,
        AnalysisRefused,
        target_spec,
    )

    jobs = [uuid4() for _ in range(MAX_ANALYSIS_JOBS)]

    spec = target_spec(round_id=None, group_id=None, job_ids=[*jobs, jobs[0]])
    assert len(spec.job_ids) == MAX_ANALYSIS_JOBS == 200
    with pytest.raises(AnalysisRefused, match="at most 200"):
        target_spec(round_id=None, group_id=None, job_ids=[*jobs, uuid4()])


async def test_the_jobs_cap_answers_422_on_the_wire(client, users) -> None:
    """The upload maps the refusal to 422 before reading any job or the body; reads
    take any number (PR 827), since a launch does."""
    query = "&".join(f"job_id={uuid4()}" for _ in range(201))

    response = await client.post(
        f"/analyses?{query}&producer=p", content=b"", headers={**as_user(OWNER), **GZIP}
    )

    assert response.status_code == 422


async def test_a_jobs_target_must_be_finished_runs(
    client, session, users, tmp_path: Path
) -> None:
    """Codex (PR 814): a queued job or a non-run job of the caller's is no finished run,
    so naming it is the target's own 404, as for a job that is not theirs."""
    queued = JobSubmission(harbor_job_config={}, submitted_by=OWNER)
    build = JobSubmission(
        harbor_job_config={},
        submitted_by=OWNER,
        kind="image_build",
        status=RunStatus.SUCCEEDED,
    )
    session.add_all([queued, build])
    await session.commit()

    for job_id in (queued.job_id, build.job_id):
        refused = await client.post(
            f"/analyses?job_id={job_id}&producer=p",
            content=_report(tmp_path / str(job_id)),
            headers={**as_user(OWNER), **GZIP},
        )
        assert refused.status_code == 404, refused.text


async def test_the_foreign_job_filter_reads_only_each_candidates_jobs(
    client, session, users
) -> None:
    """Codex security (PR 814): the non-admin filter is a NOT EXISTS correlated to the
    candidate analysis, not a scan of every other user's analysis_jobs rows."""
    from sqlalchemy import event

    job_id = (await _job(session, OWNER)).job_id
    connection = (await session.connection()).sync_connection
    seen: list[str] = []

    def record(conn, cursor, statement, *args) -> None:  # noqa: ANN001
        """Keep each statement the list issues."""
        seen.append(statement)

    event.listen(connection, "before_cursor_execute", record)
    try:
        listed = await client.get(f"/analyses?job_id={job_id}", headers=as_user(OWNER))
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert listed.status_code == 200
    page = next(s for s in seen if "FROM analyses" in s and "LIMIT" in s)
    assert "NOT (EXISTS" in page
    assert "analysis_jobs.analysis_id = analyses.analysis_id" in page


async def test_a_jobs_analysis_stays_listed_while_its_job_is_retried(
    client, session, users, tmp_path: Path
) -> None:
    """gitar (PR 814): a retry moves a failed run back to running; its recorded
    analyses still list, since only an upload needs a finished run."""
    job_id = (await _job(session, OWNER)).job_id
    published = await client.post(
        f"/analyses?job_id={job_id}&producer=p",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(status=RunStatus.RUNNING)
    )
    await session.commit()

    listed = await client.get(f"/analyses?job_id={job_id}", headers=as_user(OWNER))

    assert listed.status_code == 200, listed.text
    assert [row["analysis_id"] for row in listed.json()] == [
        published.json()["analysis_id"]
    ]


async def test_a_jobs_list_reads_as_many_jobs_as_a_launch_takes(
    client, session, users
) -> None:
    """Codex (PR 827): a launch takes any number of jobs, so the analysis page's list
    of that same target must not answer 422 past the upload cap."""
    jobs = [
        JobSubmission(
            harbor_job_config={}, submitted_by=OWNER, status=RunStatus.SUCCEEDED
        )
        for _ in range(MAX_ANALYSIS_JOBS + 1)
    ]
    session.add_all(jobs)
    await session.commit()

    listed = await client.get(
        "/analyses",
        params=[("job_id", str(job.job_id)) for job in jobs],
        headers=as_user(OWNER),
    )

    assert listed.status_code == 200, listed.text
    assert listed.json() == []


async def test_a_revision_names_only_a_round(
    client, session, users, tmp_path: Path
) -> None:
    """Codex (PR 814): only a round has revisions, so a run group or jobs upload that
    names one is a 422 rather than a 201 that dropped it."""
    group_id = (await _custom_run_group(session, OWNER)).group_id

    refused = await client.post(
        f"/analyses?group_id={group_id}&producer=p&revision=2",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )

    assert refused.status_code == 422, refused.text
    assert "revision" in refused.text


async def test_a_non_run_job_is_never_an_analysis_target(
    client, session, users
) -> None:
    """Codex (PR 814): only a harbor run is a jobs target, on reads as on uploads; the
    finished-status rule alone is what reads relax."""
    build = JobSubmission(
        harbor_job_config={},
        submitted_by=OWNER,
        kind="image_build",
        status=RunStatus.SUCCEEDED,
    )
    session.add(build)
    await session.commit()

    listed = await client.get(
        f"/analyses?job_id={build.job_id}", headers=as_user(OWNER)
    )

    assert listed.status_code == 404, listed.text


async def test_an_uploaded_report_file_a_reader_cannot_open_is_refused(
    client, session, users, tmp_path: Path
) -> None:
    """Codex (PR 827), parity with filing: an upload whose results.csv is not UTF-8
    is refused rather than published with a file the reader answers 422 for."""
    from ge_api.services.bundles import archive_dir

    job_id = (await _job(session, OWNER)).job_id
    root = tmp_path / "r"
    root.mkdir()
    (root / "SUMMARY.md").write_text("# Run analysis\n")
    (root / "results.csv").write_bytes(b"\xff\xfe not utf-8")

    refused = await client.post(
        f"/analyses?job_id={job_id}&producer=p",
        content=archive_dir(root),
        headers={**as_user(OWNER), **GZIP},
    )

    assert refused.status_code == 422, refused.text
    assert "results.csv is not UTF-8 text" in refused.text


async def test_an_uploaded_file_past_its_reader_cap_is_refused_before_it_is_stored(
    client, session, users, tmp_path: Path, api_app
) -> None:
    """Codex (PR 1139): a file past what a reader opens was written to the content
    store whole before the upload was refused; it is refused as it streams in."""
    from hashlib import sha256

    from ge_api.services.bundles import archive_dir

    job_id = (await _job(session, OWNER)).job_id
    root = tmp_path / "r"
    (root / "sections").mkdir(parents=True)
    (root / "SUMMARY.md").write_text("# Run analysis\n")
    oversized = b"x" * (2 * 1024 * 1024 + 1)
    (root / "sections" / "big.md").write_bytes(oversized)

    refused = await client.post(
        f"/analyses?job_id={job_id}&producer=p",
        content=archive_dir(root),
        headers={**as_user(OWNER), **GZIP},
    )

    assert refused.status_code == 422, refused.text
    assert "sections/big.md is past the 2 MiB a reader can open" in refused.text
    digest = "sha256:" + sha256(oversized).hexdigest()
    assert not await api_app.state.services.storage.exists(digest)


async def test_metrics_larger_than_prose_limit_publish_and_read(
    client, session, users, tmp_path: Path
) -> None:
    """Large structured reports use the same bounded limit on publish and read."""
    from ge_api.services.bundles import archive_dir

    job_id = (await _job(session, OWNER)).job_id
    root = tmp_path / "r"
    root.mkdir()
    (root / "SUMMARY.md").write_text("# Metrics\n")
    content = '{"executions":[]}' + " " * (3 * 1024 * 1024)
    (root / "metrics.json").write_text(content)
    response = await client.post(
        f"/analyses?job_id={job_id}&producer=p",
        content=archive_dir(root),
        headers={**as_user(OWNER), **GZIP},
    )
    assert response.status_code == 201, response.text
    read = await client.get(
        f"/analyses/{response.json()['analysis_id']}/files/content?path=metrics.json",
        headers=as_user(OWNER),
    )
    assert read.status_code == 200, read.text
    assert read.json()["content"] == content


@pytest.fixture
async def public_metric_reports(session, users, api_app, two_publications):  # noqa: F811
    """Two hosted public round reports containing confidential execution metrics."""
    from test_dataset_reads_api import _stored_round

    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    publications = two_publications
    stored = await _stored_round(session, publications["alpha"])
    storage = api_app.state.services.storage
    entries = []
    for name, raw in {
        "SUMMARY.md": b"# Public summary",
        "sections/review/analysis.md": b"# Public narrative",
        "run.json": b'{"executions":[{"model":"private-model"}]}',
        "results.csv": b"task_id,reward\nprivate-task,0.5",
        "ledger.tsv": b"trial_id\nprivate-trial",
        "raw/trial.json": b'{"prompt":"private-prompt"}',
        "facts/trial.md": b"Private trial facts",
        "briefs/trial.md": b"Private analyst input",
        "metrics.json": (
            b'{"schema":1,"extractor_version":1,"executions":[],"hidden":"rubric-hint"}'
        ),
        "recommendations.json": b'{"suggestions":[]}',
    }.items():
        blob = await storage.put_bytes(raw)
        entries.append(LayerEntry(name, blob.digest, len(raw)))
    manifest = await storage.put_bytes(encode_layer_manifest(entries))
    rows = [
        Analysis(
            target_kind="round",
            round_id=stored.round_id,
            round_revision=stored.revision,
            membership_digest=stored.membership_digest,
            submitted_by=OWNER,
            public_inputs=True,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="ready",
            manifest_digest=manifest.digest,
            file_count=len(entries),
            unpacked_bytes=sum(e.size for e in entries),
        )
        for _ in range(2)
    ]
    session.add_all(rows)
    await session.commit()
    return rows


@pytest.mark.parametrize(
    "viewer,allowed", [(OWNER, True), ("dev-admin", True), (STRANGER, False)]
)
@pytest.mark.parametrize("route", ["analyses", "round-analyses"])
async def test_public_round_metrics_retain_owner_privacy(
    client, public_metric_reports, viewer, allowed, route
) -> None:
    """Public summaries stay readable while metrics listing and direct reads agree."""
    row = public_metric_reports[0]
    url = f"/{route}/{row.analysis_id}"
    detail = await client.get(url + "/files", headers=as_user(viewer))
    assert detail.status_code == 200
    listed = [entry["path"] for entry in detail.json()["files"]]
    assert ("metrics.json" in listed) is allowed
    summary = await client.get(
        url + "/files/content?path=SUMMARY.md", headers=as_user(viewer)
    )
    assert summary.status_code == 200
    for path in (
        "metrics.json",
        "run.json",
        "raw/trial.json",
        "facts/trial.md",
        "briefs/trial.md",
    ):
        assert (path in listed) is allowed
        evidence = await client.get(
            url + "/files/content", params={"path": path}, headers=as_user(viewer)
        )
        assert evidence.status_code == (200 if allowed else 404), path
    narrative = await client.get(
        url + "/files/content?path=sections/review/analysis.md", headers=as_user(viewer)
    )
    assert narrative.status_code == 200
    for path in ("results.csv", "ledger.tsv"):
        assert path in listed
        public_result = await client.get(
            url + "/files/content", params={"path": path}, headers=as_user(viewer)
        )
        assert public_result.status_code == 200


async def test_public_round_metrics_cannot_be_synthesized_by_another_viewer(
    client, session, api_app, public_metric_reports, monkeypatch
) -> None:
    """Public summary access grants neither comparison launch nor staging access."""
    from unittest.mock import AsyncMock

    from test_plugin_inputs import _reads
    from test_plugin_runs_api import _launch, _own_pick, _set_up

    from ge_api.plugin_inputs import comparison_inputs
    from ge_api.services import plugin_runs
    from ge_api.services.analyses import AnalysisTargetMissing, target_spec
    from ge_core.ports.identity import Principal, Role

    monkeypatch.setattr(
        plugin_runs,
        "validate_models_for_selected_credential",
        AsyncMock(return_value={}),
    )
    await _set_up(client)
    await _own_pick(client, STRANGER)
    ids = [row.analysis_id for row in public_metric_reports]
    response = await _launch(
        client,
        STRANGER,
        analysis_ids=[str(i) for i in ids],
        baseline_analysis_id=ids[0],
    )
    assert response.status_code == 404, response.text
    spec = target_spec(
        round_id=None,
        group_id=None,
        job_ids=(),
        analysis_ids=ids,
        baseline_analysis_id=ids[0],
    )
    with pytest.raises(AnalysisTargetMissing):
        await comparison_inputs(
            session,
            _reads(api_app, None),
            Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
            spec,
        )


async def test_saved_comparisons_recheck_round_metric_access(
    client, session, public_metric_reports
) -> None:
    """An existing synthesis cannot retain access to another owner's metrics."""
    from ge_api.db.tables import AnalysisSource

    source = public_metric_reports[0]
    comparison = Analysis(
        target_kind="comparison",
        submitted_by=STRANGER,
        public_inputs=False,
        producer="run-analysis@0.4.0",
        status="ready",
        baseline_analysis_id=source.analysis_id,
        manifest_digest=source.manifest_digest,
        file_count=source.file_count,
        unpacked_bytes=source.unpacked_bytes,
    )
    session.add(comparison)
    await session.flush()
    session.add_all(
        [
            AnalysisSource(
                analysis_id=comparison.analysis_id, source_analysis_id=s.analysis_id
            )
            for s in public_metric_reports
        ]
    )
    await session.commit()
    response = await client.get(
        f"/analyses/{comparison.analysis_id}", headers=as_user(STRANGER)
    )
    assert response.status_code == 404
    assert (
        await client.get(
            f"/analyses/{comparison.analysis_id}", headers=as_user("dev-admin")
        )
    ).status_code == 200


async def test_group_metrics_keep_existing_group_viewer_access(
    client, session, public_metric_reports
) -> None:
    """A group owner retains access when an admin published its report."""
    source = public_metric_reports[0]
    group = await _custom_run_group(session, OWNER)
    row = Analysis(
        target_kind="run_group",
        group_id=group.group_id,
        submitted_by="dev-admin",
        public_inputs=True,
        producer="run-analysis@0.4.0",
        status="ready",
        manifest_digest=source.manifest_digest,
        file_count=source.file_count,
        unpacked_bytes=source.unpacked_bytes,
    )
    session.add(row)
    await session.commit()
    response = await client.get(
        f"/analyses/{row.analysis_id}/files/content?path=metrics.json",
        headers=as_user(OWNER),
    )
    assert response.status_code == 200


@pytest.mark.parametrize("reader", ["metrics", "recommendations"])
async def test_comparison_metrics_decode_does_not_run_on_api_event_loop(
    monkeypatch, reader
):
    """Source validation leaves the request loop available during JSON decoding."""
    import threading
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.analysis_targets import AnalysisStatus
    from ge_api.services import analyses

    loop_thread = threading.get_ident()
    decoder_threads = []
    decode = analyses.json.loads

    def recording_decode(content):
        """Record the actual decoder thread while preserving JSON validation."""
        decoder_threads.append(threading.get_ident())
        return decode(content)

    monkeypatch.setattr(analyses.json, "loads", recording_decode)
    monkeypatch.setattr(
        analyses,
        "find_analysis_file",
        AsyncMock(return_value=SimpleNamespace(path="metrics.json")),
    )
    monkeypatch.setattr(
        analyses,
        "read_analysis_file",
        AsyncMock(
            return_value=SimpleNamespace(
                content=(
                    '{"schema":1,"extractor_version":1,"executions":[]}'
                    if reader == "metrics"
                    else '{"suggestions":[]}'
                )
            )
        ),
    )
    analysis = SimpleNamespace(agent="codex", status=AnalysisStatus.READY)
    if reader == "metrics":
        await analyses.require_comparison_metrics(None, None, analysis)
    else:
        await analyses.read_recommendations(None, None, analysis)
    assert decoder_threads and all(thread != loop_thread for thread in decoder_threads)


async def test_a_report_cannot_supply_the_apps_measured_numbers(monkeypatch):
    """`measured` is the app's word, so a report's own copy stays out of the brief."""
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.services import analyses

    claimed = [{"label": "Mean reward", "verdict": "improved", "delta": 9}]
    document = {
        "measured": claimed,
        "suggestions": [{"id": "run:1", "measured": claimed}, "not an object"],
        "known_issues": [{"id": "issue:1", "measured": claimed}],
    }
    monkeypatch.setattr(
        analyses,
        "read_analysis_file",
        AsyncMock(return_value=SimpleNamespace(content=json.dumps(document))),
    )

    read = await analyses.read_recommendations(None, None, SimpleNamespace())

    assert read == {
        "suggestions": [{"id": "run:1"}, "not an object"],
        "known_issues": [{"id": "issue:1"}],
    }


@pytest.mark.parametrize("target", ["jobs", "run_group"])
async def test_analysis_page_fills_after_private_source_authorization(
    client, session, users, tmp_path, target
):
    """Unreadable private overlays cannot consume the authorized report page."""
    from datetime import UTC, datetime, timedelta

    from ge_api.db.tables import SkillOverlay

    job = await _job(session, OWNER)
    group = await _custom_run_group(session, OWNER) if target == "run_group" else None
    query = f"group_id={group.group_id}" if group else f"job_id={job.job_id}"
    uploaded = await client.post(
        f"/analyses?{query}&producer=p",
        content=_report(tmp_path / "readable"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert uploaded.status_code == 201, uploaded.text
    overlay = SkillOverlay(
        owner_id=OWNER,
        manifest_digest=DIGEST,
        folders=["private"],
        file_count=1,
        unpacked_bytes=1,
    )
    session.add(overlay)
    await session.flush()
    timestamp = datetime.now(UTC) + timedelta(minutes=1)
    for _ in range(51):
        row = Analysis(
            target_kind=target,
            group_id=group.group_id if group else None,
            submitted_by=OWNER,
            producer="run-analysis@0.1.0",
            status="queued",
            public_inputs=False,
            skill_overlay_id=overlay.overlay_id,
            created_at=timestamp,
        )
        session.add(row)
        await session.flush()
        if not group:
            session.add(AnalysisJob(analysis_id=row.analysis_id, job_id=job.job_id))
    await session.commit()
    page = await client.get(f"/analyses?{query}&limit=1", headers=as_user("dev-admin"))
    assert page.status_code == 200, page.text
    assert [row["analysis_id"] for row in page.json()] == [
        uploaded.json()["analysis_id"]
    ]


async def test_a_run_groups_analysis_list_has_every_analysis(
    client, session, users, tmp_path: Path
) -> None:
    """With no limit asked, the list holds all of a run's analyses, past the old 50,
    so the Analyze tab's picker can show and delete each one."""
    group = await _custom_run_group(session, OWNER)
    report = _report(tmp_path / "r")
    for _ in range(51):
        published = await client.post(
            f"/analyses?group_id={group.group_id}&producer=run-analysis",
            content=report,
            headers={**as_user(OWNER), **GZIP},
        )
        assert published.status_code == 201, published.text

    listed = await client.get(
        f"/analyses?group_id={group.group_id}", headers=as_user(OWNER)
    )

    assert listed.status_code == 200, listed.text
    assert len(listed.json()) == 51
    limited = await client.get(
        f"/analyses?group_id={group.group_id}&limit=3", headers=as_user(OWNER)
    )
    assert len(limited.json()) == 3


async def test_a_huge_limit_reads_in_bounded_pages(
    client, session, users, tmp_path: Path
) -> None:
    """A `limit` past any SQL range still answers: the database is read 50 rows at a
    time and the limit only decides where the list stops."""
    group = await _custom_run_group(session, OWNER)
    published = await client.post(
        f"/analyses?group_id={group.group_id}&producer=run-analysis",
        content=_report(tmp_path / "r"),
        headers={**as_user(OWNER), **GZIP},
    )
    assert published.status_code == 201, published.text

    listed = await client.get(
        f"/analyses?group_id={group.group_id}&limit=99999999999999999999",
        headers=as_user(OWNER),
    )

    assert listed.status_code == 200, listed.text
    assert [a["analysis_id"] for a in listed.json()] == [
        published.json()["analysis_id"]
    ]
