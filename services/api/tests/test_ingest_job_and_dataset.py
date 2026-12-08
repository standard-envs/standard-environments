"""Unit checks for ingest's job and dataset upserts, manifest reads and run settling."""

import hashlib
import json
import logging
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import Dataset, EnvironmentImage, JobSubmission, Trial
from ge_api.services import canonical_task_counts, ingest
from ge_api.services.images import ResolvedImage
from ge_api.services.ingest import (
    DatasetIngestReport,
    ImageCache,
    IngestError,
    JobIngestReport,
    ManifestEntry,
    TaskOutcome,
    TrialOutcome,
    _count_files,
    _ensure_submission,
    _imported_submission,
    _revalidate_repaired,
    _root_scripts,
    _upsert_dataset,
    ingest_dataset,
    ingest_job,
    package_root,
    read_dataset_manifest,
)
from ge_api.services.results import QuarantinedTrial
from ge_core.models.catalog import ImageOrigin
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

LOGGER = "ge_api.services.ingest"
PRINCIPAL: Any = SimpleNamespace(user_id="user-1")
DATASET_ID = UUID("00000000-0000-4000-8000-000000000620")


def _sql(statement: Any) -> str:
    """The statement as PostgreSQL text with its values written in."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


class _Session:
    """Answers reads from the rows it holds, by compiled statement, and logs writes."""

    def __init__(
        self,
        *,
        submissions: dict[UUID, JobSubmission] | None = None,
        tasks: dict[str, UUID] | None = None,
        trials: dict[UUID, Any] | None = None,
        datasets: list[Dataset] | None = None,
        rowcount: int | None = None,
    ) -> None:
        """Hold the rows a read may find: submissions by Harbor id, tasks by digest."""
        self.submissions = submissions or {}
        self.tasks = tasks or {}
        self.trials = trials or {}
        self.datasets = datasets or []
        self.rowcount = rowcount
        self.added: list[Any] = []
        self.reads: list[str] = []
        self.executed: list[str] = []
        self.calls: list[str] = []

    async def scalar(self, statement: Any) -> Any:
        """The first row that every `column = 'value'` test in the statement accepts."""
        text = _sql(statement)
        self.reads.append(text)
        if "FROM job_submissions" in text:
            wanted = re.findall(r"jobs\.harbor_job_id = '([^']*)'", text)
            assert wanted, f"unfiltered read: {text}"
            return next(
                (
                    row
                    for harbor_id, row in self.submissions.items()
                    if all(value == str(harbor_id) for value in wanted)
                ),
                None,
            )
        if "FROM tasks" in text:
            wanted = re.findall(r"tasks\.digest = '([^']*)'", text)
            assert wanted, f"unfiltered read: {text}"
            return next(
                (
                    task_id
                    for digest, task_id in self.tasks.items()
                    if all(value == digest for value in wanted)
                ),
                None,
            )
        if "FROM datasets" in text:
            wanted = re.findall(r"datasets\.(\w+) = '([^']*)'", text)
            assert wanted, f"unfiltered read: {text}"
            return next(
                (
                    row
                    for row in self.datasets
                    if all(str(getattr(row, col)) == value for col, value in wanted)
                ),
                None,
            )
        raise AssertionError(f"unexpected read: {text}")

    async def scalars(self, statement: Any) -> list[Any]:
        """The lock batch's reads, which find no row indexed yet."""
        return []

    async def get(self, model: Any, key: Any) -> Any:
        """The trial stored under *key*, which is the only model ingest gets."""
        assert model is Trial
        return self.trials.get(key)

    def add(self, row: Any) -> None:
        """Record the row handed over for writing."""
        self.added.append(row)

    async def flush(self) -> None:
        """Give each new submission the id the database would."""
        self.calls.append("flush")
        for row in self.added:
            if isinstance(row, JobSubmission) and row.job_id is None:
                row.job_id = uuid4()

    async def commit(self) -> None:
        """Record a commit."""
        self.calls.append("commit")

    async def rollback(self) -> None:
        """Record a rollback."""
        self.calls.append("rollback")

    async def execute(self, statement: Any) -> Any:
        """Record the statement and report the rows the driver would."""
        self.executed.append(_sql(statement))
        self.calls.append("execute")
        return SimpleNamespace(rowcount=self.rowcount)


def _session(**rows: Any) -> Any:
    """A `_Session` the service functions accept as their session."""
    return _Session(**rows)


# --- manifest reads ----------------------------------------------------------


def test_a_dataset_without_a_manifest_is_refused(tmp_path):
    """A directory with no `dataset.toml` is not a dataset, and the error says where."""
    with pytest.raises(IngestError, match=f"no dataset.toml at {tmp_path}"):
        read_dataset_manifest(tmp_path)


def test_a_manifest_that_is_not_toml_is_refused_with_the_parse_error(tmp_path):
    """The refusal names the file and keeps the parser's own error as its cause."""
    (tmp_path / "dataset.toml").write_text("[dataset\nname = ")
    with pytest.raises(IngestError) as refused:
        read_dataset_manifest(tmp_path)
    assert f"{tmp_path / 'dataset.toml'} is not valid TOML: " in str(refused.value)
    assert isinstance(refused.value.__cause__, tomllib.TOMLDecodeError)


def test_the_manifest_yields_its_dataset_block_and_named_task_rows(tmp_path):
    """Rows without a name are dropped, and a digest counts only when it is text."""
    (tmp_path / "dataset.toml").write_text(
        '[dataset]\nname = "acme/suite"\n\n'
        '[[tasks]]\nname = "acme/one"\ndigest = "sha256:aa"\n\n'
        '[[tasks]]\nname = "acme/two"\ndigest = 7\n\n'
        '[[tasks]]\ndigest = "sha256:cc"\n'
    )
    dataset, entries = read_dataset_manifest(tmp_path)
    assert dataset == {"name": "acme/suite"}
    assert entries == [
        ManifestEntry("acme/one", "sha256:aa"),
        ManifestEntry("acme/two", None),
    ]


# --- package layout ----------------------------------------------------------


@pytest.mark.parametrize(
    ("build_context_at", "expected"),
    [("pkg/tasks", "pkg/tasks"), ("pkg", "pkg"), (None, None)],
)
def test_package_root_is_the_path_or_its_parent_holding_the_build_context(
    tmp_path, build_context_at, expected
):
    """`tasks/` may be named instead of the package; with no `environment/`, none."""
    (tmp_path / "pkg" / "tasks").mkdir(parents=True)
    if build_context_at:
        (tmp_path / build_context_at / "environment").mkdir()
    found = package_root(tmp_path / "pkg" / "tasks")
    assert found == (tmp_path / expected if expected else None)


def test_root_scripts_are_the_regular_files_at_the_package_root_in_order(tmp_path):
    """Directories, symlinks and files below the root are not scripts."""
    for name in ("m.sh", "c.sh", "x.sh", "a.sh", "q.sh"):
        (tmp_path / name).write_text("")
    (tmp_path / "environment").mkdir()
    (tmp_path / "environment" / "nested.sh").write_text("")
    (tmp_path / "alias.sh").symlink_to(tmp_path / "m.sh")
    assert _root_scripts(tmp_path) == [
        tmp_path / name for name in ("a.sh", "c.sh", "m.sh", "q.sh", "x.sh")
    ]


def test_count_files_counts_regular_files_below_the_source(tmp_path):
    """Files at any depth count once; directories and symlinks do not."""
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "top.txt").write_text("")
    (tmp_path / "a" / "one.txt").write_text("")
    (tmp_path / "a" / "b" / "two.txt").write_text("")
    (tmp_path / "alias.txt").symlink_to(tmp_path / "top.txt")
    assert _count_files(tmp_path) == 3


def test_the_job_report_counts_drifted_trials_within_ingested():
    """A trial indexed under our digest is both ingested and drifted."""
    report = JobIngestReport(
        outcomes=[
            TrialOutcome("a", status="ingested"),
            TrialOutcome("b", status="ingested_drifted"),
            TrialOutcome("c", status="ingested_drifted"),
            TrialOutcome("d", status="already_indexed"),
        ]
    )
    assert report.ingested == 3
    assert report.ingested_drifted == 2


# --- submission lookup and reconstruction ------------------------------------


@pytest.mark.parametrize("payload", [{}, {"id": "not-a-uuid"}, {"id": 7}])
async def test_a_payload_without_a_uuid_names_no_submission_and_reads_nothing(payload):
    """No Harbor id means no lookup, so no earlier import is claimed."""
    session = _session(submissions={uuid4(): JobSubmission()})
    assert await _imported_submission(session, payload) is None
    assert session.reads == []


async def test_the_submission_is_the_one_whose_job_carries_the_harbor_id():
    """Another job's submission is not returned, and an unknown id finds none."""
    harbor_id = uuid4()
    mine = JobSubmission(job_id=uuid4())
    session = _session(submissions={harbor_id: mine, uuid4(): JobSubmission()})
    assert await _imported_submission(session, {"id": str(harbor_id)}) is mine
    assert "JOIN jobs ON jobs.job_id = job_submissions.job_id" in session.reads[0]
    assert await _imported_submission(session, {"id": str(uuid4())}) is None


def _write_json(path: Path, document: Any) -> Path:
    """Write *document* as JSON at *path* and return the path."""
    path.write_text(json.dumps(document))
    return path


async def test_an_import_of_a_known_job_reuses_its_submission(tmp_path):
    """The submission an earlier import wrote is returned, and nothing is added."""
    harbor_id = uuid4()
    earlier = JobSubmission(job_id=uuid4())
    session = _session(submissions={harbor_id: earlier})
    found = await _ensure_submission(
        session, PRINCIPAL, tmp_path, {"id": str(harbor_id)}
    )
    assert found == (earlier, False)
    assert session.added == []
    assert session.calls == []


async def test_a_new_job_directory_becomes_a_finished_external_submission(tmp_path):
    """The row is rebuilt from the directory: lock, config, paths and Harbor's times."""
    _write_json(
        tmp_path / "lock.json", {"trials": [{"environment": {"type": "modal"}}]}
    )
    _write_json(tmp_path / "config.json", {"n_attempts": 2})
    payload = {
        "id": str(uuid4()),
        "started_at": "2026-05-01T10:00:00",
        "finished_at": "2026-05-01T11:30:00+00:00",
    }
    session = _session()
    submission, created = await _ensure_submission(
        session, PRINCIPAL, tmp_path, payload
    )
    assert created is True
    assert session.added == [submission]
    assert session.calls == ["flush"]
    assert submission.job_id is not None
    assert submission.kind == "harbor_run"
    assert submission.submitted_by == "user-1"
    assert submission.status == RunStatus.SUCCEEDED
    assert submission.orchestration == "external"
    assert submission.environment == "modal"
    assert submission.harbor_job_config == {"n_attempts": 2}
    assert submission.output_dir == str(tmp_path)
    assert submission.started_at == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    assert submission.finished_at == datetime(2026, 5, 1, 11, 30, tzinfo=UTC)


async def test_a_job_with_no_finish_time_is_recorded_as_still_running(tmp_path):
    """A snapshot with no `finished_at` is running, and a bare directory is docker."""
    session = _session()
    submission, created = await _ensure_submission(
        session, PRINCIPAL, tmp_path, {"id": str(uuid4())}
    )
    assert created is True
    assert submission.status == RunStatus.RUNNING
    assert submission.finished_at is None
    assert submission.started_at is None
    assert submission.environment == "docker"
    assert submission.harbor_job_config == {}


# --- dataset upsert ----------------------------------------------------------


def _corpus_hash(*pairs: tuple[str, str]) -> str:
    """The hash of sorted `name\\0digest` lines, written out rather than imported."""
    lines = "".join(f"{name}\0{digest}\n" for name, digest in sorted(pairs))
    return "sha256:" + hashlib.sha256(lines.encode()).hexdigest()


ENTRIES = [
    ManifestEntry("acme/task-b", "sha256:bb"),
    ManifestEntry("acme/task-a", "sha256:aa"),
]
ENTRIES_HASH = _corpus_hash(("acme/task-a", "sha256:aa"), ("acme/task-b", "sha256:bb"))


async def test_a_new_corpus_becomes_a_dataset_row_keyed_on_its_content():
    """The row carries the manifest's name, version, description and task count."""
    manifest = {
        "name": "acme/suite",
        "version": "1.2.0",
        "description": "Two tasks",
        "extra": 1,
    }
    session = _session()
    row = await _upsert_dataset(
        session, manifest, ENTRIES, DatasetIngestReport(dataset_name="fallback")
    )
    assert session.added == [row]
    assert session.calls == ["flush"]
    assert row.name == "acme/suite"
    assert row.org == "acme"
    assert row.version == "1.2.0"
    assert row.description == "Two tasks"
    assert row.content_hash == ENTRIES_HASH
    assert row.task_count == 2
    assert row.harbor_payload == manifest


async def test_the_same_corpus_reuses_its_row_and_a_changed_one_gets_its_own():
    """A suite is a manifest: new digests under an old name make a second suite."""
    known = Dataset(name="acme/suite", content_hash=ENTRIES_HASH)
    session = _session(
        datasets=[
            Dataset(name="other/suite", content_hash=ENTRIES_HASH),
            Dataset(name="acme/suite", content_hash="sha256:older"),
            known,
        ]
    )
    report = DatasetIngestReport(dataset_name="fallback")
    manifest = {"name": "acme/suite"}
    assert await _upsert_dataset(session, manifest, ENTRIES, report) is known
    assert session.added == []
    changed = [ManifestEntry("acme/task-a", "sha256:new"), ENTRIES[0]]
    second = await _upsert_dataset(session, manifest, changed, report)
    assert second is not known
    assert second.content_hash != ENTRIES_HASH
    assert session.added == [second]


@pytest.mark.parametrize(
    ("manifest", "name", "org", "version", "description"),
    [
        ({}, "fallback", "fallback", None, None),
        (
            {"name": "/odd", "version": 1.0, "description": 5},
            "/odd",
            "/odd",
            None,
            None,
        ),
        ({"name": "", "version": "2"}, "fallback", "fallback", "2", None),
        ({"name": "acme/team/suite"}, "acme/team/suite", "acme", None, None),
    ],
)
async def test_dataset_fields_fall_back_when_the_manifest_does_not_say(
    manifest, name, org, version, description
):
    """The name falls back to the report's, the org to the name, and non-text drops."""
    row = await _upsert_dataset(
        _session(), manifest, ENTRIES, DatasetIngestReport(dataset_name="fallback")
    )
    assert (row.name, row.org, row.version, row.description) == (
        name,
        org,
        version,
        description,
    )


# --- image attribution -------------------------------------------------------


def _interning(monkeypatch: pytest.MonkeyPatch, rows: dict[str, EnvironmentImage]):
    """Resolve and record images from *rows*, which is where `intern` sends them."""

    async def resolve(reference: str) -> ResolvedImage:
        """A resolved image for *reference*."""
        return ResolvedImage(
            reference=reference, repository=reference, tag="1", registry_host=None
        )

    async def record(session: Any, resolved: ResolvedImage, **_: Any) -> Any:
        """The image row *rows* holds for the resolved reference."""
        return rows[resolved.reference]

    monkeypatch.setattr(ingest, "resolve_image", resolve)
    monkeypatch.setattr(ingest, "record_image", record)


async def test_attribution_reads_nothing_when_no_image_was_interned():
    """A cache with no rows has nothing to attribute and sends no update."""
    session = _session(rowcount=5)
    cache = ImageCache(session, origin=ImageOrigin.IMPORTED)
    assert await cache.attribute_to_dataset(uuid4()) == 0
    assert session.calls == []


async def test_attribution_updates_only_unclaimed_imported_images_it_interned(
    monkeypatch,
):
    """The update names the interned ids and the dataset, then leaves claimed rows."""
    interned = {"a:1": uuid4(), "b:1": uuid4()}
    rows = {
        ref: EnvironmentImage(image_id=image_id) for ref, image_id in interned.items()
    }
    _interning(monkeypatch, rows)
    session = _session(rowcount=2)
    cache = ImageCache(session, origin=ImageOrigin.IMPORTED)
    for reference in rows:
        await cache.intern(reference)
    dataset_id = uuid4()
    assert await cache.attribute_to_dataset(dataset_id) == 2
    (update,) = session.executed
    assert update.startswith("UPDATE environment_images SET imported_from_dataset_id=")
    assert f"imported_from_dataset_id='{dataset_id}'" in update
    for image_id in interned.values():
        assert f"'{image_id}'" in update
    assert "AND environment_images.image_origin = 'imported'" in update
    assert "AND environment_images.imported_from_dataset_id IS NULL" in update
    assert session.calls == ["execute", "flush"]


@pytest.mark.parametrize(("rowcount", "expected"), [(3, 3), (0, 0), (None, 0)])
async def test_attribution_reports_the_rows_the_driver_changed(
    monkeypatch, rowcount, expected
):
    """No rowcount from the driver is reported as no row attributed."""
    _interning(monkeypatch, {"a:1": EnvironmentImage(image_id=uuid4())})
    cache = ImageCache(_session(rowcount=rowcount), origin=ImageOrigin.IMPORTED)
    await cache.intern("a:1")
    assert await cache.attribute_to_dataset(uuid4()) == expected


# --- run settling ------------------------------------------------------------


@pytest.mark.parametrize(
    ("failed", "repaired", "expected"),
    [
        (False, True, ["commit", "revalidate", "commit"]),
        (True, True, ["rollback", "revalidate", "commit"]),
        (False, False, ["commit"]),
        (True, False, ["rollback"]),
    ],
)
async def test_settling_a_run_revalidates_repaired_tasks_after_its_commit_or_rollback(
    monkeypatch, failed, repaired, expected
):
    """The transaction settles first; returns revalidate only for repaired tasks."""
    session = _session()
    revalidate = AsyncMock(side_effect=lambda *_: session.calls.append("revalidate"))
    monkeypatch.setattr(ingest, "revalidate_returns", revalidate)
    ids = [uuid4(), uuid4()] if repaired else []
    await _revalidate_repaired(session, ids, failed=failed)
    assert session.calls == expected
    if repaired:
        revalidate.assert_awaited_once_with(session, ids)
    else:
        revalidate.assert_not_awaited()


# --- ingest_dataset ----------------------------------------------------------

ROOT = Path("/dataset")
CONTEXT = object()
STORAGE: Any = object()


def _dataset_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    count: int = 3,
    outcomes: list[TaskOutcome] | None = None,
    component: Any = None,
) -> SimpleNamespace:
    """Replace what `ingest_dataset` calls outside itself and return the doubles."""
    entries = [ManifestEntry(f"acme/task-{i}", f"sha256:{i}") for i in range(count)]
    manifest = {"name": "acme/suite"}
    monkeypatch.setattr(
        ingest, "read_dataset_manifest", Mock(return_value=(manifest, entries))
    )
    monkeypatch.setattr(ingest, "detect_harbor_version", Mock(return_value=None))
    monkeypatch.setattr(ingest, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(ingest, "lock_orgs", AsyncMock())
    monkeypatch.setattr(
        canonical_task_counts, "lock_task_writes", AsyncMock(return_value=[])
    )
    one_task = AsyncMock(
        side_effect=outcomes
        or [TaskOutcome(name=e.qualified_name, status="verified") for e in entries]
    )
    store_context = AsyncMock(return_value=CONTEXT)
    build_context = AsyncMock(return_value=component)
    package_sources = AsyncMock()
    row = SimpleNamespace(dataset_id=DATASET_ID, content_hash="sha256:suite")
    upsert = AsyncMock(return_value=row)
    resolved = ResolvedImage(
        reference="base:1", repository="base", tag="1", registry_host=None
    )
    caches: list[SimpleNamespace] = []

    def image_cache(session: Any, **kwargs: Any) -> SimpleNamespace:
        """Record how the cache is built, and answer the calls the run makes on it."""
        interned: list[str] = []

        async def intern(reference: str) -> None:
            """Record the reference."""
            interned.append(reference)

        cache = SimpleNamespace(
            session=session,
            kwargs=kwargs,
            interned=interned,
            intern=intern,
            resolutions={"base:1": resolved},
            attribute_to_dataset=AsyncMock(return_value=4),
        )
        caches.append(cache)
        return cache

    monkeypatch.setattr(ingest, "_ingest_one_task", one_task)
    monkeypatch.setattr(ingest, "_store_build_context", store_context)
    monkeypatch.setattr(ingest, "_ingest_build_context", build_context)
    monkeypatch.setattr(ingest, "_ingest_package_sources", package_sources)
    monkeypatch.setattr(ingest, "_upsert_dataset", upsert)
    monkeypatch.setattr(ingest, "ImageCache", image_cache)
    return SimpleNamespace(
        manifest=manifest,
        one_task=one_task,
        store_context=store_context,
        build_context=build_context,
        package_sources=package_sources,
        upsert=upsert,
        entries=entries,
        row=row,
        resolved=resolved,
        caches=caches,
    )


@pytest.mark.parametrize("allow", [True, False])
async def test_digest_drift_is_announced_and_handed_to_every_task_only_when_allowed(
    monkeypatch, caplog, allow
):
    """The warning and the per-task flag come from one switch, and default to off."""
    doubles = _dataset_run(monkeypatch)
    caplog.set_level(logging.WARNING, logger=LOGGER)
    await ingest_dataset(
        _session(),
        STORAGE,
        PRINCIPAL,
        ROOT,
        record_images=False,
        allow_digest_drift=allow,
    )
    warned = [
        r.getMessage()
        for r in caplog.records
        if r.name == LOGGER and r.levelno == logging.WARNING
    ]
    assert any("digest drift allowed" in message for message in warned) is allow
    flags = [
        call.kwargs["allow_digest_drift"] for call in doubles.one_task.await_args_list
    ]
    assert flags == [allow] * 3


async def test_an_imported_corpus_builds_its_image_cache_from_its_build_context(
    monkeypatch,
):
    """The cache is imported-origin and linked to the build context's component."""
    component = SimpleNamespace(component_id=uuid4())
    doubles = _dataset_run(monkeypatch, component=component)
    session: Any = _session()
    storage, principal = STORAGE, PRINCIPAL
    report = await ingest_dataset(
        session,
        storage,
        principal,
        ROOT,
        extra_images=["grader:1", "other:2"],
    )
    doubles.store_context.assert_awaited_once_with(storage, ROOT)
    args = doubles.build_context.await_args.args
    assert args[:5] == (session, principal, ROOT, doubles.manifest, CONTEXT)
    assert args[5] is report
    (cache,) = doubles.caches
    assert cache.session is session
    assert cache.kwargs == {
        "origin": ImageOrigin.IMPORTED,
        "build_context_component_id": component.component_id,
        "enabled": True,
    }
    assert cache.interned == ["grader:1", "other:2"]
    for call in doubles.one_task.await_args_list:
        assert call.kwargs["images"] is cache


async def test_a_corpus_with_no_build_context_links_its_images_to_no_component(
    monkeypatch,
):
    """Without a build context component the cache is built with no component id."""
    doubles = _dataset_run(monkeypatch, component=None)
    await ingest_dataset(_session(), STORAGE, PRINCIPAL, ROOT)
    (cache,) = doubles.caches
    assert cache.kwargs["build_context_component_id"] is None


async def test_the_report_carries_the_resolved_images_and_the_attribution_count(
    monkeypatch,
):
    """Images are copied into the report; the dataset's id attributes them once."""
    doubles = _dataset_run(monkeypatch)
    session = _session()
    report = await ingest_dataset(session, STORAGE, PRINCIPAL, ROOT)
    doubles.upsert.assert_awaited_once_with(
        session, doubles.manifest, doubles.entries, report
    )
    (cache,) = doubles.caches
    # Review finding shown invalid: a report with `images = {}` or the cache's own
    # dict fails these two checks (both planted in the survey), so they do not echo it.
    assert report.images == {"base:1": doubles.resolved}
    assert report.images is not cache.resolutions
    cache.attribute_to_dataset.assert_awaited_once_with(DATASET_ID)
    assert report.images_attributed == 4
    assert report.dataset_id == DATASET_ID
    assert report.content_hash == "sha256:suite"


async def test_a_dry_run_builds_a_disabled_cache_and_writes_no_dataset(monkeypatch):
    """Nothing is stored, upserted or attributed; the cache is built disabled."""
    doubles = _dataset_run(monkeypatch)
    report = await ingest_dataset(_session(), STORAGE, PRINCIPAL, ROOT, dry_run=True)
    doubles.store_context.assert_not_awaited()
    assert doubles.build_context.await_args.args[4] is None
    (cache,) = doubles.caches
    assert cache.kwargs["enabled"] is False
    doubles.package_sources.assert_not_awaited()
    doubles.upsert.assert_not_awaited()
    cache.attribute_to_dataset.assert_not_awaited()
    assert report.images_attributed == 0
    assert report.dataset_id is None


async def test_a_run_that_records_no_images_builds_no_cache(monkeypatch):
    """Without `record_images` there is no cache, no context and no attribution."""
    doubles = _dataset_run(monkeypatch)
    report = await ingest_dataset(
        _session(), STORAGE, PRINCIPAL, ROOT, record_images=False
    )
    assert doubles.caches == []
    doubles.build_context.assert_not_awaited()
    assert report.images == {}
    assert report.images_attributed == 0
    assert report.dataset_id == DATASET_ID
    assert [c.kwargs["images"] for c in doubles.one_task.await_args_list] == [None] * 3


async def test_a_run_that_selects_no_task_attributes_and_upserts_nothing(monkeypatch):
    """With nothing attempted there is no dataset row, so no image is attributed."""
    doubles = _dataset_run(monkeypatch)
    report = await ingest_dataset(_session(), STORAGE, PRINCIPAL, ROOT, limit=0)
    doubles.upsert.assert_not_awaited()
    doubles.caches[0].attribute_to_dataset.assert_not_awaited()
    assert report.attempted == 0
    assert report.images == {"base:1": doubles.resolved}


@pytest.mark.parametrize(("count", "calls"), [(3, 1), (25, 1), (26, 2)])
async def test_progress_is_reported_every_batch_and_on_the_last_task(
    monkeypatch, count, calls
):
    """The callback gets the report each 25 tasks and again at the end."""
    _dataset_run(monkeypatch, count=count)
    on_progress = Mock()
    report = await ingest_dataset(
        _session(),
        STORAGE,
        PRINCIPAL,
        ROOT,
        record_images=False,
        on_progress=on_progress,
    )
    assert on_progress.call_count == calls
    assert all(call.args == (report,) for call in on_progress.call_args_list)


def _repaired(count: int) -> list[TaskOutcome]:
    """Outcomes for *count* tasks, each of which repaired a task."""
    return [
        TaskOutcome(name=f"acme/task-{i}", status="verified", repaired_task_id=uuid4())
        for i in range(count)
    ]


async def test_a_committing_run_revalidates_the_tasks_it_repaired_once_at_the_end(
    monkeypatch,
):
    """After its batches commit, the run settles and revalidates the repaired ids."""
    outcomes = _repaired(3)
    _dataset_run(monkeypatch, outcomes=outcomes)
    session: Any = _session()
    revalidate = AsyncMock(side_effect=lambda *_: session.calls.append("revalidate"))
    monkeypatch.setattr(ingest, "revalidate_returns", revalidate)
    await ingest_dataset(
        session, STORAGE, PRINCIPAL, ROOT, commit_every=2, record_images=False
    )
    revalidate.assert_awaited_once_with(session, [o.repaired_task_id for o in outcomes])
    assert session.calls == ["commit", "commit", "revalidate", "commit"]


@pytest.mark.parametrize(
    ("commit_every", "dry_run", "outcomes", "calls"),
    [
        (None, False, _repaired(3), []),
        (3, False, None, ["commit"]),
        (3, True, _repaired(3), []),
    ],
)
async def test_a_run_revalidates_only_when_it_commits_and_repaired_something(
    monkeypatch, commit_every, dry_run, outcomes, calls
):
    """A caller that owns the commit, or a run with no repair, settles nothing extra."""
    _dataset_run(monkeypatch, outcomes=outcomes)
    revalidate = AsyncMock()
    monkeypatch.setattr(ingest, "revalidate_returns", revalidate)
    session = _session()
    await ingest_dataset(
        session,
        STORAGE,
        PRINCIPAL,
        ROOT,
        commit_every=commit_every,
        dry_run=dry_run,
        record_images=False,
    )
    revalidate.assert_not_awaited()
    assert session.calls == calls


# --- ingest_job --------------------------------------------------------------

BUNDLES = Path("/bundles")


def _job_dir(root: Path, trials: tuple[str, ...], **payload: Any) -> tuple[Path, dict]:
    """A Harbor job directory with a lock file in each trial, and its `result.json`."""
    document = {"id": str(uuid4()), **payload}
    _write_json(root / "result.json", document)
    for name in trials:
        (root / name).mkdir()
        _write_json(root / name / "lock.json", {})
    return root, document


def _candidate(name: str, *, trial_id: UUID | None = None, rewards: int = 1) -> Any:
    """A parsed trial result as the shared reader hands it over."""
    return SimpleNamespace(
        result={
            "trial_name": name,
            "id": str(trial_id or uuid4()),
            "verifier_result": {"rewards": {f"r{i}": 1.0 for i in range(rewards)}},
        }
    )


def _job_run(
    monkeypatch: pytest.MonkeyPatch,
    candidates: list[Any],
    *,
    quarantined: tuple[QuarantinedTrial, ...] = (),
    n_rewards: int = 7,
    checks_lock: bool = False,
) -> SimpleNamespace:
    """Replace the shared reader and the result writer, and return the doubles."""
    read = Mock(return_value=SimpleNamespace(candidates=candidates))
    summary = SimpleNamespace(
        n_rewards=n_rewards,
        quarantined=quarantined,
        n_quarantined=len(quarantined),
    )
    write = AsyncMock(return_value=summary)
    checks = AsyncMock(return_value=checks_lock)
    monkeypatch.setattr(ingest, "_read_trial_results", read)
    monkeypatch.setattr(ingest, "ingest_job_result", write)
    monkeypatch.setattr(ingest, "_checks_agent_lock", checks)
    monkeypatch.setattr(
        ingest, "get_settings", lambda: SimpleNamespace(bundle_root=BUNDLES)
    )
    return SimpleNamespace(read=read, write=write, checks=checks, summary=summary)


async def test_a_directory_without_a_result_document_is_not_indexed(tmp_path):
    """No job `result.json` is an error, raised before anything is read or written."""
    session = _session()
    with pytest.raises(IngestError, match=f"no result.json at {tmp_path}; nothing"):
        await ingest_job(session, STORAGE, PRINCIPAL, tmp_path)
    assert session.calls == []


async def test_only_directories_holding_a_lock_file_are_trials(tmp_path, monkeypatch):
    """Harbor writes a lock file for each trial it starts, and for nothing else."""
    job, document = _job_dir(tmp_path, ("t1", "t2"))
    (job / "logs").mkdir()
    (job / "notes.txt").write_text("")
    _job_run(monkeypatch, [])
    report = await ingest_job(_session(), STORAGE, PRINCIPAL, job, dry_run=True)
    assert report.trial_dirs == 2
    assert [o.trial_name for o in report.outcomes] == ["t1", "t2"]
    assert report.harbor_job_id == UUID(document["id"])


async def test_a_dry_run_reports_the_trials_and_writes_nothing(tmp_path, monkeypatch):
    """Rewards are summed from the classified trials; nothing is written."""
    job, _ = _job_dir(tmp_path, ("t1", "t2", "t3"))
    doubles = _job_run(
        monkeypatch, [_candidate("t1", rewards=2), _candidate("t2", rewards=3)]
    )
    monkeypatch.setattr(
        ingest, "time", SimpleNamespace(monotonic=Mock(side_effect=[10.0, 12.5]))
    )
    session: Any = _session()
    report = await ingest_job(session, STORAGE, PRINCIPAL, job, dry_run=True)
    assert report.dry_run is True
    assert report.rewards_written == 5
    assert report.elapsed_seconds == 2.5
    assert report.job_id is None
    assert report.job_created is False
    assert [o.status for o in report.outcomes] == [
        "ingested",
        "ingested",
        "incomplete",
    ]
    assert session.added == []
    doubles.write.assert_not_awaited()


async def test_the_shared_reader_is_given_the_job_directory_and_bundle_root(
    tmp_path, monkeypatch
):
    """A local corpus resolves its tasks under this machine's bundle root."""
    job, _ = _job_dir(tmp_path, ("t1",))
    doubles = _job_run(monkeypatch, [])
    as_text: Any = str(job)
    await ingest_job(_session(), STORAGE, PRINCIPAL, as_text, dry_run=True)
    doubles.read.assert_called_once_with(
        job, task_bundle_root=BUNDLES, read_agent_lock=False
    )


@pytest.mark.parametrize(
    ("earlier_import", "checks_lock", "reads_lock"),
    [(False, True, False), (True, True, True), (True, False, False)],
)
async def test_the_agent_lock_is_read_only_for_an_earlier_import_that_checks_it(
    tmp_path, monkeypatch, earlier_import, checks_lock, reads_lock
):
    """A submission this import creates names no source agent, so none is read."""
    job, document = _job_dir(tmp_path, ("t1",))
    earlier = JobSubmission(job_id=uuid4())
    doubles = _job_run(monkeypatch, [], checks_lock=checks_lock)
    session: Any = _session(
        submissions={UUID(document["id"]): earlier} if earlier_import else {}
    )
    await ingest_job(session, STORAGE, PRINCIPAL, job, dry_run=True)
    assert doubles.read.call_args.kwargs["read_agent_lock"] is reads_lock
    if earlier_import:
        doubles.checks.assert_awaited_once_with(session, earlier.job_id)
    else:
        doubles.checks.assert_not_awaited()


@pytest.mark.parametrize(
    ("limit", "kept"),
    [(None, ["t1", "t2", "t3"]), (2, ["t1", "t2"]), (0, [])],
)
async def test_a_limit_keeps_the_first_directories_and_their_results_only(
    tmp_path, monkeypatch, limit, kept
):
    """Both the report and the writer see the same leading trials, in name order."""
    job, _ = _job_dir(tmp_path, ("t2", "t3", "t1"))
    candidates = {name: _candidate(name) for name in ("t1", "t2", "t3")}
    doubles = _job_run(monkeypatch, list(candidates.values()))
    report = await ingest_job(_session(), STORAGE, PRINCIPAL, job, limit=limit)
    assert [o.trial_name for o in report.outcomes] == kept
    assert report.trial_dirs == 3
    assert doubles.write.await_args.kwargs["_trial_candidates"] == [
        candidates[name] for name in kept
    ]


async def test_results_are_matched_to_trials_by_their_trial_name(tmp_path, monkeypatch):
    """A result that is not a mapping, or names no trial, belongs to no directory."""
    job, _ = _job_dir(tmp_path, ("t1", "t2"))
    mine = _candidate("t2", rewards=2)
    nameless = SimpleNamespace(result={"id": str(uuid4())})
    garbled = SimpleNamespace(result="not a mapping")
    doubles = _job_run(monkeypatch, [nameless, garbled, mine])
    report = await ingest_job(_session(), STORAGE, PRINCIPAL, job)
    assert [(o.trial_name, o.status) for o in report.outcomes] == [
        ("t1", "incomplete"),
        ("t2", "ingested"),
    ]
    assert report.outcomes[1].reward_count == 2
    assert doubles.write.await_args.kwargs["_trial_candidates"] == [mine]


async def test_a_new_job_is_written_through_the_result_writer_under_a_new_submission(
    tmp_path, monkeypatch
):
    """The writer gets the submission's job id, the payload and the import's facts."""
    job, document = _job_dir(tmp_path, ("t1",))
    mine = _candidate("t1")
    doubles = _job_run(monkeypatch, [mine], n_rewards=7)
    session: Any = _session()
    catalogs: Any = object()
    report = await ingest_job(session, STORAGE, PRINCIPAL, job, model_catalogs=catalogs)
    (submission,) = session.added
    assert (submission.submitted_by, submission.output_dir) == ("user-1", str(job))
    assert report.job_id == submission.job_id
    assert report.job_created is True
    assert report.harbor_job_id == UUID(document["id"])
    assert report.rewards_written == 7
    assert doubles.write.await_args.args == (session, submission.job_id, document)
    assert doubles.write.await_args.kwargs == {
        "submitted_by": "user-1",
        "credential_source": CredentialSource.UNKNOWN,
        "output_dir": job,
        "_trial_candidates": [mine],
        "model_catalogs": catalogs,
    }


async def test_a_reimport_writes_under_the_submission_an_earlier_import_made(
    tmp_path, monkeypatch
):
    """The same Harbor job is not split across a second submission."""
    job, document = _job_dir(tmp_path, ("t1",))
    earlier = JobSubmission(job_id=uuid4())
    doubles = _job_run(monkeypatch, [_candidate("t1")])
    session: Any = _session(submissions={UUID(document["id"]): earlier})
    report = await ingest_job(session, STORAGE, PRINCIPAL, job)
    assert report.job_id == earlier.job_id
    assert report.job_created is False
    assert session.added == []
    assert doubles.write.await_args.args[1] == earlier.job_id


async def test_a_quarantined_trial_is_a_failed_import_with_the_reason_named(
    tmp_path, monkeypatch
):
    """Only trials with a result that the writer refused fail; waiting ones stay put."""
    job, _ = _job_dir(tmp_path, ("ta", "tb", "tc", "td"))
    (job / "td" / "result.json").write_text("{damaged")
    refused, kept = uuid4(), uuid4()
    _job_run(
        monkeypatch,
        [
            _candidate("ta", trial_id=refused, rewards=2),
            _candidate("tb", trial_id=kept),
        ],
        quarantined=(
            QuarantinedTrial(None, "no usable id"),
            QuarantinedTrial(refused, "reward out of range"),
        ),
    )
    report = await ingest_job(_session(), STORAGE, PRINCIPAL, job)
    by_name = {o.trial_name: o for o in report.outcomes}
    assert by_name["ta"].status == "failed"
    assert by_name["ta"].reward_count == 0
    assert by_name["ta"].detail == (
        "trial result quarantined after structural validation (reward out of range)"
    )
    assert (by_name["tb"].status, by_name["tb"].reward_count) == ("ingested", 1)
    assert by_name["tb"].detail is None
    assert by_name["tc"].status == "incomplete"
    assert by_name["td"].status == "unreadable"
    assert by_name["td"].detail == "result.json present but unparseable"
    assert report.rewards_written == 7


async def test_the_import_logs_what_it_found_and_what_it_wrote(
    tmp_path, monkeypatch, caplog
):
    """Operators read the directory counts before the write and the totals after it."""
    names = [f"t{i:02}" for i in range(15)]
    job, document = _job_dir(tmp_path, tuple(names))
    ingested, refused, existing = names[:5], names[5:7], names[7:11]
    unreadable = names[14]  # names[11:14] have no result document: incomplete
    (job / unreadable / "result.json").write_text("{damaged")
    ids = {name: uuid4() for name in names}
    _job_run(
        monkeypatch,
        [_candidate(n, trial_id=ids[n]) for n in ingested + refused + existing],
        quarantined=tuple(QuarantinedTrial(ids[n], "bad") for n in refused),
        n_rewards=9,
    )
    monkeypatch.setattr(
        ingest, "time", SimpleNamespace(monotonic=Mock(side_effect=[10.0, 13.0]))
    )
    session: Any = _session(trials={ids[n]: object() for n in existing})
    caplog.set_level(logging.INFO, logger=LOGGER)
    await ingest_job(session, STORAGE, PRINCIPAL, job)
    (submission,) = session.added
    before, after = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert before == (
        f"ingesting job {submission.job_id} (harbor {document['id']}): "
        "15 trial dirs, 11 with results"
    )
    assert after == (
        f"job {submission.job_id}: 5 trials ingested, 4 already indexed, "
        "3 incomplete, 1 unreadable, 2 quarantined, 9 rewards, 3s"
    )


async def test_the_import_log_counts_the_directories_a_limit_selects(
    tmp_path, monkeypatch, caplog
):
    """A limited import reports the directories it took, not every one in the job."""
    job, _ = _job_dir(tmp_path, ("t1", "t2", "t3"))
    _job_run(monkeypatch, [])
    caplog.set_level(logging.INFO, logger=LOGGER)
    await ingest_job(_session(), STORAGE, PRINCIPAL, job, limit=2)
    messages = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert "2 trial dirs, 0 with results" in messages[0]
