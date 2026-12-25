"""An uploaded run names the version its own files match, by the hashes Harbor wrote,
and says when it ran and when it was uploaded."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from harbor.models.task.task import Task as HarborTask
from harbor.publisher.packager import Packager
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, Task
from ge_api.services import cli_run_import, runs
from ge_api.services import task_history as history
from ge_api.services.bundles import authored_hashes, prepare_bundle
from ge_api.services.imported_runs import imported_run_read
from ge_api.testing import write_bundle
from ge_cli_core.repo_manifest import LAUNCHER
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
#: Files of the task folder that a package lists under `launcher_files`.
OVERRIDES = ("tests/local.yaml", ".gitignore", "tests/.harborignore")
#: One uploaded result and the run read it becomes; the web table renders the same file.
FIXTURE = json.loads(
    (
        Path(__file__).parents[3] / "web/src/data/__fixtures__/uploaded-run.json"
    ).read_text()
)
SOURCE = FIXTURE["result"]["id"]
UPLOADED = datetime.fromisoformat(FIXTURE["uploaded_at"])


class _Clock(datetime):
    """The importer's clock, a second later each time it is read."""

    reads = 0

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        """The moment of the upload, then each second after it."""
        cls.reads += 1
        return UPLOADED + timedelta(seconds=cls.reads - 1)


@pytest.fixture(autouse=True)
def _uploaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Import at the moment the shared fixture says its result was uploaded."""
    monkeypatch.setattr(_Clock, "reads", 0)
    monkeypatch.setattr(cli_run_import, "datetime", _Clock)


def _folder(root: Path, answer: str = "one", ignored: str | None = None) -> Path:
    """The task folder its owner keeps and runs, which may ignore one file."""
    task = write_bundle(root, name="team/task")
    (task / "tests/answer.txt").write_text(answer)
    (task / OVERRIDES[0]).write_text("services: {}\n")
    if ignored:
        (task / ".gitignore").write_text(ignored)
        (task / ignored).write_text("left out of the digest, counted in the checksum")
    return task


# Review finding shown invalid: real folders on disk stay far under a second a test (the
# slowest took 0.06 s), and only Harbor's own hashing of one can prove ours.
def _hashes(task: Path) -> tuple[str, str]:
    """What Harbor itself records for a run of *task*: its lock digest and checksum."""
    with pytest.warns(DeprecationWarning, match="Task.checksum"):
        checksum = HarborTask(task).checksum
    return f"sha256:{Packager.compute_content_hash(task)[0]}", checksum


async def _pushed(
    storage: LocalFileStorage, task: Path, version: int, *, launcher: str | None
) -> Task:
    """The row a push of *task* leaves: a package's when it has a *launcher*."""
    content = task.with_name(f"{task.name}-pushed-{version}")
    shutil.copytree(task, content)
    if launcher is not None:
        for override in filter(lambda name: (content / name).exists(), OVERRIDES):
            held = content / LAUNCHER / "task" / override
            held.parent.mkdir(parents=True, exist_ok=True)
            (content / override).rename(held)
        (content / LAUNCHER / "start.sh").write_text(launcher)
    prepared = await prepare_bundle(storage, content)
    return Task(
        task_id=uuid4(),
        org="team",
        name="task",
        version=version,
        contributor_id="owner",
        digest=prepared.digest,
        archive_digest=prepared.archive_digest,
    )


async def _upload(
    storage: LocalFileStorage,
    digest: str | None,
    checksum: str | None,
    *,
    regrades: str | None = None,
    folder: str = "t",
    result: dict[str, Any] | None = None,
) -> list[LayerEntry]:
    """One graded run's files, with the hashes Harbor wrote into them; or those of a
    regrade of the run *regrades*. *result* changes what Harbor wrote."""
    documents: dict[str, dict[str, Any]] = {
        "result.json": FIXTURE["result"] | {"task_checksum": checksum, **(result or {})}
    }
    if digest:
        documents["lock.json"] = {"task": {"digest": digest}}
    if regrades:
        ran = documents.pop("lock.json", {})
        origin = {"action": "regrade", "trial_id": regrades, **ran}
        documents["result.json"]["id"] = str(uuid4())
        documents["lock.json"] = {**ran, "source_trial": origin}
    entries = []
    for name, document in documents.items():
        raw = json.dumps(document).encode()
        stored = await storage.put_bytes(raw)
        entries.append(
            LayerEntry(f"jobs/j/{folder}/{name}", stored.digest, len(raw), mode=0o644)
        )
    return entries


class _Rows:
    """The database rows one import reads and writes, behind a mocked session."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, versions: list[Task]) -> None:
        """Hold *versions*, and stand in for the shared result ingest."""
        self.jobs: dict[UUID, JobSubmission] = {}
        self.trial = SimpleNamespace(task_id=None, artifacts_digest=None)
        self.session = AsyncMock()
        self.session.begin_nested = Mock(return_value=AsyncMock())
        self.session.add = Mock(
            side_effect=lambda job: self.jobs.update({job.job_id: job})
        )
        filed = {version.task_id: version for version in versions}
        self.session.get.side_effect = lambda model, key: (
            filed if model is Task else self.jobs
        ).get(key)
        self.session.get_one.return_value = self.trial
        self.session.scalar.side_effect = lambda query: next(
            (v for v in versions if v.digest in query.compile().params.values()), None
        )
        self.session.scalars.side_effect = lambda query: sorted(
            versions,
            key=lambda v: v.version,
            reverse="ORDER BY tasks.version" not in str(query),
        )
        monkeypatch.setattr(history, "ingest_job_result", self._ingest)
        monkeypatch.setattr(history, "_set_one_trial_stats", AsyncMock())

    async def _ingest(self, *_: Any, **kwargs: Any) -> SimpleNamespace:
        """Keep the version the trial row is filed under."""
        [self.trial.task_id] = kwargs["_task_id_overrides"].values()
        return SimpleNamespace(n_trials=1, n_quarantined=0)

    @property
    def job(self) -> JobSubmission:
        """The one run row the import left."""
        [job] = self.jobs.values()
        return job

    @property
    def asked(self) -> list[UUID]:
        """The runs asked for, each safe beside the ask a trigger already made."""
        statements = [
            call.args[0].compile(dialect=postgresql.dialect())
            for call in self.session.execute.await_args_list
        ]
        asks = [s for s in statements if "INSERT INTO run_list_asks" in str(s)]
        assert all("ON CONFLICT DO NOTHING" in str(ask) for ask in asks)
        return [ask.params["job_id"] for ask in asks]

    async def push(
        self, storage: LocalFileStorage, task: Task, entries: list[LayerEntry]
    ) -> dict[str, int]:
        """Import the uploaded run files with a push of *task*."""
        return await history.import_history(self.session, storage, OWNER, task, entries)


@pytest.mark.parametrize("ignored", [None, "tests/run.log"], ids=["", "ignore-file"])
@pytest.mark.parametrize("launcher", ["#!/bin/sh\n", None], ids=["package", "plain"])
async def test_a_stored_version_hashes_as_harbor_hashes_the_owners_folder(
    tmp_path: Path, launcher: str | None, ignored: str | None
) -> None:
    """Harbor's own functions are the oracle, over the folder no push has touched."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "task", ignored=ignored)
    row = await _pushed(storage, task, 1, launcher=launcher)
    assert row.archive_digest is not None
    own = _hashes(task)
    assert (row.digest == own[0]) is (launcher is None)
    assert await authored_hashes(storage, row.archive_digest) == own


@pytest.mark.parametrize("launcher", ["#!/bin/sh\n", None], ids=["package", "plain"])
async def test_a_stored_version_keeps_harbors_own_file_rules(
    tmp_path: Path, launcher: str | None
) -> None:
    """Harbor counts a root trajectory and leaves out what a rules file hides, and the
    rules file. Rules outside a test or solution folder hide nothing."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "task")
    (task / "trajectory.json").write_text("{}")
    (task / ".harborignore").write_text("answer.txt\n")
    (task / "tests/.harborignore").write_text("*.log\nlocal.yaml\ncache/\n")
    (task / "tests/cache").mkdir()
    for hidden in ("tests/run.log", "tests/cache/a.txt"):
        (task / hidden).write_text("hidden")
    row = await _pushed(storage, task, 1, launcher=launcher)
    assert row.archive_digest is not None
    assert await authored_hashes(storage, row.archive_digest) == _hashes(task)


@pytest.mark.parametrize("proof", ["lock-digest", "checksum"])
async def test_an_uploaded_run_names_the_version_its_files_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proof: str
) -> None:
    """The run and its trial are filed under the version that ran, not the newest."""
    storage = LocalFileStorage(tmp_path / "cas")
    ran, newer = _folder(tmp_path / "a"), _folder(tmp_path / "b", "two")
    versions = [
        await _pushed(storage, ran, 1, launcher="one"),
        # A launcher change alone makes a version with the same task files.
        await _pushed(storage, ran, 2, launcher="two"),
        await _pushed(storage, newer, 3, launcher="two"),
    ]
    digest, checksum = _hashes(ran)
    entries = await _upload(
        storage, digest if proof == "lock-digest" else None, checksum
    )
    rows = _Rows(monkeypatch, versions)
    assert (await rows.push(storage, versions[2], entries))["imported"] == 1
    imported = rows.job.imported_history
    assert imported is not None and imported["version"] == 1
    assert rows.job.task_id == rows.trial.task_id == versions[0].task_id
    # Only a lock says what graded the run, so only then do its totals compare.
    assert imported["comparable"] is (proof == "lock-digest")


@pytest.mark.parametrize(("cached", "named"), [(False, 2), (True, 1)])
async def test_the_checksum_tells_versions_of_one_digest_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool, named: int
) -> None:
    """The digest leaves files out that the checksum counts, a plugin's among them. A
    checksum changed by a cache settles nothing, so the first version is named."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    versions = []
    for number in (1, 2):
        (task / "team").mkdir(exist_ok=True)
        (task / "team/plugin.md").write_text(f"plugin {number}")
        versions.append(await _pushed(storage, task, number, launcher="one"))
    if cached:
        (task / "tests/__pycache__").mkdir()
        (task / "tests/__pycache__/check.pyc").write_bytes(b"cache")
    rows = _Rows(monkeypatch, versions)
    await rows.push(storage, versions[1], await _upload(storage, *_hashes(task)))
    assert (rows.job.imported_history or {})["version"] == named


async def test_a_version_is_read_once_and_none_after_the_one_that_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One import's attempts share what was read, and a later one reads on from it."""
    storage = LocalFileStorage(tmp_path / "cas")
    tasks = [_folder(tmp_path / answer, answer) for answer in ("one", "two", "three")]
    versions = [
        await _pushed(storage, task, number, launcher="one")
        for number, task in enumerate(tasks, 1)
    ]
    rows = _Rows(monkeypatch, versions)
    hashed = AsyncMock(side_effect=authored_hashes)
    monkeypatch.setattr(history, "authored_hashes", hashed)
    scan = history._Versions(rows.session, storage, versions[0])
    for ran, read in ((0, 1), (2, 3), (1, 3)):
        digest, checksum = _hashes(tasks[ran])
        attempt = history.Attempt(
            {"task_checksum": checksum},
            history._TrialEvidence(),
            {"executed": digest, "parent": None},
            b"",
        )
        assert await scan.executed(attempt, None) is versions[ran]
        assert [call.args[1] for call in hashed.await_args_list] == [
            version.archive_digest for version in versions[:read]
        ]


async def test_one_changed_file_leaves_the_version_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files that match no version prove none, even with a checksum that does."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    version = await _pushed(storage, task, 1, launcher="one")
    _, stored_checksum = _hashes(task)
    (task / "tests/answer.txt").write_text("changed")
    digest, checksum = _hashes(task)
    for lock, recorded in ((digest, stored_checksum), (None, checksum), (None, None)):
        rows = _Rows(monkeypatch, [version])
        await rows.push(storage, version, await _upload(storage, lock, recorded))
        imported = rows.job.imported_history
        assert imported is not None
        assert (imported["version"], imported["comparable"]) == (None, False)
        assert rows.job.task_id == version.task_id


@pytest.mark.parametrize("parent", [None, SOURCE], ids=["original", "regrade"])
async def test_a_regrades_own_checksum_names_no_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: str | None
) -> None:
    """It is of the task that graded, which need not be the version that ran. A version
    whose stored files are gone or are no file list stops no later one from matching."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    gone = Task(version=1, archive_digest="sha256:" + "0" * 64, digest="gone")
    listless = (await storage.put_bytes(b"{}")).digest
    broken = Task(version=2, archive_digest=listless, digest="broken")
    version = await _pushed(storage, task, 3, launcher="one")
    rows = _Rows(monkeypatch, [gone, broken, version])
    attempt = history.Attempt(
        {"task_checksum": _hashes(task)[1]},
        history._TrialEvidence(),
        {"executed": None, "parent": parent},
        b"",
    )
    found = await history._Versions(rows.session, storage, version).executed(
        attempt, None
    )
    assert found is (None if parent else version)


@pytest.mark.parametrize("locked", [True, False], ids=["lock", "no-lock"])
async def test_a_regrade_names_the_version_of_the_run_it_regrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: bool
) -> None:
    """Only the run's own checksum tells these two versions apart; its regrade's is of
    another task."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    versions = []
    for number in (1, 2):
        (task / "team").mkdir(exist_ok=True)
        (task / "team/plugin.md").write_text(f"plugin {number}")
        versions.append(await _pushed(storage, task, number, launcher="one"))
    newest = await _pushed(storage, _folder(tmp_path / "b", "two"), 3, launcher="one")
    digest, checksum = _hashes(task)
    lock = digest if locked else None
    rows = _Rows(monkeypatch, [*versions, newest])
    await rows.push(storage, newest, await _upload(storage, lock, checksum))
    regrade = await _upload(storage, lock, "f" * 64, regrades=SOURCE)
    assert (await rows.push(storage, newest, regrade))["imported"] == 1
    ran, graded = rows.jobs.values()
    for job in (ran, graded):
        assert (job.imported_history or {})["version"] == 2
        assert job.task_id == versions[1].task_id


async def test_a_run_of_the_stored_files_reads_no_file_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The digest a version is stored under still finds it, with no storage read."""
    storage = LocalFileStorage(tmp_path / "cas")
    version = await _pushed(storage, _folder(tmp_path / "a"), 1, launcher="one")
    rows = _Rows(monkeypatch, [version])
    monkeypatch.setattr(history, "authored_hashes", (hashed := AsyncMock()))
    await rows.push(storage, version, await _upload(storage, version.digest, "0" * 64))
    assert (rows.job.imported_history or {})["version"] == 1
    hashed.assert_not_awaited()


@pytest.mark.parametrize(
    ("ran", "purged"),
    [(1, False), (2, False), (1, True)],
    ids=["an-older-version", "the-version-it-is-filed-under", "deleted-run"],
)
async def test_a_repeated_import_fills_in_the_version_an_older_one_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: int, purged: bool
) -> None:
    """The same files again move the run and its trial to the version that ran, and ask
    for the run's list row, which no trigger does when only the record changes."""
    storage = LocalFileStorage(tmp_path / "cas")
    tasks = [_folder(tmp_path / "a"), _folder(tmp_path / "b", "two")]
    versions = [
        await _pushed(storage, task, number, launcher="one")
        for number, task in enumerate(tasks, 1)
    ]
    entries = await _upload(storage, *_hashes(tasks[ran - 1]))
    rows = _Rows(monkeypatch, versions)
    monkeypatch.setattr(history, "authored_hashes", AsyncMock(return_value=("", "")))
    await rows.push(storage, versions[1], entries)
    before = rows.job.imported_history
    assert before is not None and before["version"] is None
    assert rows.job.task_id == rows.trial.task_id == versions[1].task_id
    assert rows.asked == []

    monkeypatch.setattr(history, "authored_hashes", authored_hashes)
    if purged:
        rows.job.purged_at = rows.job.finished_at
    for _ in range(2):
        assert (await rows.push(storage, versions[1], entries))["reused"] == 1
    after = {**before, "version": ran, "comparable": True}
    assert rows.job.imported_history == (before if purged else after)
    filed = versions[1 if purged else ran - 1].task_id
    assert rows.job.task_id == rows.trial.task_id == filed
    assert rows.asked == ([] if purged else [rows.job.job_id])


async def test_of_two_regrades_in_one_upload_the_later_one_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The regrade submitted last decides the grade, and the folders' order says nothing
    of when each ran. One that recorded no start comes last."""
    storage = LocalFileStorage(tmp_path / "cas")
    version = await _pushed(storage, _folder(tmp_path / "a"), 1, launcher="one")
    days = {"a": "2026-01-05T11:00:00Z", "b": None, "c": "2026-01-05T10:00:00Z"}
    entries = await _upload(storage, None, None, folder="d")
    for folder, started in days.items():
        entries += await _upload(
            storage,
            None,
            None,
            regrades=SOURCE,
            folder=folder,
            result={"started_at": started},
        )
    rows = _Rows(monkeypatch, [version])
    assert (await rows.push(storage, version, entries))["imported"] == 4
    submitted = sorted(rows.jobs.values(), key=lambda job: job.submitted_at)
    ran = [FIXTURE["result"]["started_at"], days["c"], days["a"], None]
    assert [job.started_at for job in submitted] == [
        start and datetime.fromisoformat(start) for start in ran
    ]
    # Each keeps a moment of this upload, none of them shared.
    assert [job.submitted_at for job in submitted] == [
        UPLOADED + timedelta(seconds=n) for n in range(4)
    ]


@pytest.mark.parametrize("case", ["proven", "unknown", "untimed"])
async def test_the_files_the_rows_and_the_run_read_say_one_version_and_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """One uploaded result, read back through the API as the shared fixture has it."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    version = await _pushed(storage, task, 1, launcher="one")
    if case == "unknown":
        (task / "tests/answer.txt").write_text("changed")
    rows = _Rows(monkeypatch, [version])
    lacks = {"started_at": None} if case == "untimed" else None
    entries = await _upload(storage, None, _hashes(task)[1], result=lacks)
    await rows.push(storage, version, entries)
    imported = imported_run_read(rows.job, uuid4(), "gpt-6", None)
    read = runs.run_read(
        runs.RunRow(
            job=rows.job,
            stats=None,
            task=version,
            dataset=None,
            best_reward=None,
            trial_ids=(),
            evaluation_configurations=(),
            evaluation_configuration_unresolved_count=0,
            evaluation_configuration_unrecorded=(),
            reasoning_efforts=(),
            replaced_by_job_id=None,
            replaced_by_job_status=None,
            imported=imported,
        ),
        OWNER,
    ).model_dump(mode="json")
    expected = FIXTURE[case]
    assert {key: read[key] for key in expected if key != "imported"} == {
        key: value for key, value in expected.items() if key != "imported"
    }
    shown = expected["imported"]
    assert {key: read["imported"][key] for key in shown} == shown
