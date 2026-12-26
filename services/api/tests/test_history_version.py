"""An uploaded run names the version its own files match, by the hashes Harbor wrote."""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from harbor.models.task.task import Task as HarborTask
from harbor.publisher.packager import Packager
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, Task, TrialTeamMember
from ge_api.services import bundles, runs
from ge_api.services import task_history as history
from ge_api.services.bundles import authored_hashes, prepare_bundle
from ge_api.services.imported_runs import imported_run_read
from ge_api.testing import write_bundle
from ge_cli_core.repo_manifest import LAUNCHER
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.harbor.team_evidence import PlannedSeatSpec
from ge_core.layer_manifest import LayerEntry
from ge_core.ports.identity import Principal, Role
from ge_core.task_tree import ManifestTree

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


def _add_team(task: Path) -> None:
    """Give *task* a team of one, with a plugin that Harbor's digest leaves out."""
    (task / "team/p").mkdir(parents=True)
    (task / "team/p/skill.md").write_text("one")
    with (task / "task.toml").open("a") as declaration:
        declaration.write('\n[metadata.team]\nplugins = [{source = "team/p"}]\n')
        declaration.write('[[metadata.team.members]]\nname = "a"\ncli = "codex"\n')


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
        tags=prepared.metadata.tags,
    )


async def _upload(
    storage: LocalFileStorage,
    digest: str | None,
    checksum: str | None,
    *,
    regrades: str | None = None,
    graded: bool = True,
    folder: str = "t",
    recorded: Mapping[str, Any] = MappingProxyType({}),
) -> list[LayerEntry]:
    """One run's files, with the hashes Harbor wrote into them and what else it
    *recorded*; or those of a regrade of the run *regrades*."""
    documents: dict[str, dict[str, Any]] = {
        "result.json": FIXTURE["result"] | {"task_checksum": checksum} | recorded
    }
    if not graded:
        documents["result.json"]["verifier_result"] = None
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
        self.rosters: list[Any] = []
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
        """Keep the version the trial row is filed under, and the plan handed over."""
        [self.trial.task_id] = kwargs["_task_id_overrides"].values()
        self.rosters.append(kwargs["_roster"])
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


@pytest.mark.parametrize(
    ("pushed", "ran", "cached", "named"),
    [
        (["one", "two"], "two", False, (2, True)),
        (["one", "two"], "two", True, (None, False)),
        (["one", "one"], "one", True, (1, False)),
        (["one"], "one", True, (1, False)),
        (["one"], "edited", False, (1, False)),
    ],
    ids=["exact", "two-plugins", "two-launchers", "extra-files", "edited-plugin"],
)
async def test_only_the_checksum_puts_a_run_in_a_versions_comparison(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pushed: list[str],
    ran: str,
    cached: bool,
    named: tuple[int | None, bool],
) -> None:
    """The digest leaves out a plugin, so alone it names a version only when all that
    share it hold the same files. A regrade and the same files again say the same."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    (task / "team").mkdir()
    versions = []
    for number, plugin in enumerate(pushed, 1):
        (task / "team/plugin.md").write_text(plugin)
        versions.append(await _pushed(storage, task, number, launcher=str(number)))
    (task / "team/plugin.md").write_text(ran)
    if cached:
        (task / "tests/__pycache__").mkdir()
        (task / "tests/__pycache__/check.pyc").write_bytes(b"cache")
    digest, checksum = _hashes(task)
    rows = _Rows(monkeypatch, versions)
    run = await _upload(storage, digest, checksum)
    regrade = await _upload(storage, digest, "f" * 64, regrades=SOURCE)
    for outcome in ("imported", "reused"):
        for entries in (run, regrade):
            assert (await rows.push(storage, versions[-1], entries))[outcome] == 1
        assert [
            (job.imported_history["version"], job.imported_history["comparable"])
            for job in rows.jobs.values()
            if job.imported_history
        ] == [named, named]


@pytest.mark.parametrize(
    ("team", "launcher", "change", "compared"),
    [
        (True, None, None, True),
        (True, None, "team/p/skill.md", False),
        (True, None, "jobs/j/t/config.json", False),
        (True, "#!/bin/sh\n", None, True),
        (False, None, "jobs/j/t/config.json", True),
    ],
    ids=["pulled", "edited-plugin", "own-jobs", "hosted-package", "ordinary-jobs"],
)
async def test_a_stored_digest_compares_a_teams_run_only_with_its_checksum(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    team: bool,
    launcher: str | None,
    change: str | None,
    compared: bool,
) -> None:
    """A stored team task keeps our stamp, so its digest is the stored one whatever its
    plugins hold now. A run of an ordinary task reads nothing outside the digest."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    if team:
        _add_team(task)
    version = await _pushed(storage, task, 1, launcher=launcher)
    assert version.archive_digest is not None
    ran = tmp_path / "ran"
    await storage.materialise_dir(version.archive_digest, ran)
    if change:
        (ran / change).parent.mkdir(parents=True, exist_ok=True)
        (ran / change).write_text("two")
    digest, checksum = _hashes(ran)
    assert digest == version.digest
    rows = _Rows(monkeypatch, [version])
    run = await _upload(storage, digest, checksum)
    regrade = await _upload(storage, digest, "f" * 64, regrades=SOURCE)
    for entries in (run, regrade):
        assert (await rows.push(storage, version, entries))["imported"] == 1
    assert [
        (job.imported_history["version"], job.imported_history["comparable"])
        for job in rows.jobs.values()
        if job.imported_history
    ] == [(1, compared), (1, compared)]


@pytest.mark.parametrize(
    ("team", "edited", "compared"),
    [(True, False, True), (True, True, False), (False, False, True)],
    ids=["team", "team-edited-plugin", "ordinary"],
)
async def test_an_older_import_is_proven_by_the_same_files_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    team: bool,
    edited: bool,
    compared: bool,
) -> None:
    """An older import stored no `exact`, so a regrade cannot lean on it. The same files
    again prove it, or not, once, and a regrade beside them takes the answer."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    if team:
        _add_team(task)
    version = await _pushed(storage, task, 1, launcher=None)
    assert version.archive_digest is not None
    ran = tmp_path / "ran"
    await storage.materialise_dir(version.archive_digest, ran)
    if edited:
        (ran / "team/p/skill.md").write_text("two")
    rows = _Rows(monkeypatch, [version])
    run = await _upload(storage, *_hashes(ran))
    await rows.push(storage, version, run)
    original = rows.job
    older = {**(original.imported_history or {}), "comparable": True}
    del older["exact"]
    original.imported_history = older

    alone = await _upload(storage, version.digest, None, regrades=SOURCE)
    assert (await rows.push(storage, version, alone))["imported"] == 1
    regrade = [*rows.jobs.values()][-1].imported_history
    assert regrade is not None
    assert (regrade["version"], regrade["comparable"]) == (1, False)
    assert original.imported_history == older

    beside = run + await _upload(
        storage, version.digest, None, regrades=SOURCE, folder="r"
    )
    counts = await rows.push(storage, version, beside)
    assert (counts["reused"], counts["imported"]) == (1, 1)
    proof = {"exact": compared, "comparable": compared}
    assert original.imported_history == older | proof
    regrade = [*rows.jobs.values()][-1].imported_history
    assert regrade is not None
    assert (regrade["version"], regrade["comparable"]) == (1, compared)
    assert rows.asked == [original.job_id]

    stored = [job.imported_history for job in rows.jobs.values()]
    assert (await rows.push(storage, version, beside))["reused"] == 2
    assert [job.imported_history for job in rows.jobs.values()] == stored
    assert rows.asked == [original.job_id]


async def test_a_versions_files_are_hashed_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large version takes seconds to hash, and the API answers everyone from one
    loop."""
    storage = LocalFileStorage(tmp_path / "cas")
    version = await _pushed(storage, _folder(tmp_path / "a"), 1, launcher="one")
    assert version.archive_digest is not None
    threads: list[int] = []
    folder_checksum = bundles._folder_checksum

    def hashed(tree: ManifestTree) -> str:
        """The real checksum, noting the thread that computes it."""
        threads.append(threading.get_ident())
        return folder_checksum(tree)

    monkeypatch.setattr(bundles, "_folder_checksum", hashed)
    await authored_hashes(storage, version.archive_digest)
    await bundles.stored_checksum(storage, version.archive_digest)
    assert len(threads) == 2 and threading.get_ident() not in threads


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
        assert await scan.executed(attempt, None) == (versions[ran], True)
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
    assert found == ((None, False) if parent else (version, True))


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


@pytest.mark.parametrize(
    ("edited", "older", "compared"),
    [(False, False, True), (True, False, False), (False, True, False)],
    ids=["exact", "edited", "older-record"],
)
async def test_a_first_grade_compares_only_a_run_of_the_versions_own_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edited: bool,
    older: bool,
    compared: bool,
) -> None:
    """Nobody graded the run, so its own totals never compare: its record says whether
    its files matched. A record older than that proves nothing."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    version = await _pushed(storage, task, 1, launcher="one")
    if edited:
        (task / "notes.txt").write_text("not in the digest")
    digest, checksum = _hashes(task)
    rows = _Rows(monkeypatch, [version])
    run = await _upload(storage, digest, checksum, graded=False)
    await rows.push(storage, version, run)
    stored = dict(rows.job.imported_history or {})
    assert (stored["version"], stored["comparable"]) == (1, False)
    if older:
        del stored["exact"]
        rows.job.imported_history = stored
    regrade = await _upload(storage, digest, "f" * 64, regrades=SOURCE)
    assert (await rows.push(storage, version, regrade))["imported"] == 1
    _, graded = rows.jobs.values()
    assert graded.imported_history is not None
    assert graded.imported_history["version"] == 1
    assert graded.imported_history["comparable"] is compared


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
    after = {**before, "version": ran, "exact": True, "comparable": True}
    assert rows.job.imported_history == (before if purged else after)
    filed = versions[1 if purged else ran - 1].task_id
    assert rows.job.task_id == rows.trial.task_id == filed
    assert rows.asked == ([] if purged else [rows.job.job_id])


#: What Harbor records of a team run that names no effort.
TEAM_RUN = {
    "agent_info": {"name": "team-harness", "version": "1"},
    "agent_result": {"metadata": {"team": {"seats": {"lead": {"cli": "claude"}}}}},
}


def _team_folder(root: Path, effort: str) -> Path:
    """A task folder whose one agent starts at *effort*."""
    task = _folder(root)
    with (task / "task.toml").open("a") as file:
        file.write(
            '\n[[metadata.team.members]]\nname = "lead"\nrole = "orchestrator"\n'
            f'cli = "claude"\nmodel = "m"\nreasoning = "{effort}"\n'
        )
    return task


def _cached(task: Path) -> tuple[str, str]:
    """The hashes of a run whose folder also held a cache, which only the checksum
    counts, so its files are not proven to be the version's."""
    (task / "tests/__pycache__").mkdir()
    (task / "tests/__pycache__/check.pyc").write_bytes(b"cache")
    return _hashes(task)


@pytest.mark.parametrize("exact", [True, False], ids=["same-files", "same-digest"])
async def test_an_uploaded_team_run_takes_the_plan_of_the_version_that_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exact: bool
) -> None:
    """Not the newest version's. A regrade, a single agent's run and a run of files no
    push stored take none."""
    storage = LocalFileStorage(tmp_path / "cas")
    ran, newest = (
        _team_folder(tmp_path / "a", "high"),
        _team_folder(tmp_path / "b", "low"),
    )
    versions = [
        await _pushed(storage, task, number, launcher="one")
        for number, task in enumerate((ran, newest), 1)
    ]
    hashes = _hashes(ran) if exact else _cached(ran)
    team = await _upload(storage, *hashes, recorded=TEAM_RUN)
    regrade = await _upload(storage, *hashes, regrades=SOURCE, recorded=TEAM_RUN)
    rows = _Rows(monkeypatch, versions)
    for entries in (team, regrade):
        assert (await rows.push(storage, versions[1], entries))["imported"] == 1
    plan = {"lead": PlannedSeatSpec("orchestrator", "claude", "m", "high")}
    assert rows.rosters == [plan, {}]
    assert [
        (job.imported_history["version"], job.imported_history["exact"])
        for job in rows.jobs.values()
    ] == [(1, exact)] * 2
    stranger = await _upload(storage, None, "f" * 64, recorded=TEAM_RUN)
    for entries in (await _upload(storage, *hashes), stranger):
        rows = _Rows(monkeypatch, versions)
        assert (await rows.push(storage, versions[1], entries))["imported"] == 1
        assert rows.rosters == [{}]


@pytest.mark.parametrize("exact", [True, False], ids=["same-files", "same-digest"])
@pytest.mark.parametrize("record", ["version", "version-unproven", "no-version"])
async def test_a_repeated_import_fills_in_the_plan_an_older_one_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: str, exact: bool
) -> None:
    """Whether the first import had named the version that ran, with no word on its
    files or with one, or this import names it."""
    named = record != "no-version"
    storage = LocalFileStorage(tmp_path / "cas")
    ran, newest = (
        _team_folder(tmp_path / "a", "high"),
        _team_folder(tmp_path / "b", "low"),
    )
    versions = [
        await _pushed(storage, task, number, launcher="one")
        for number, task in enumerate((ran, newest), 1)
    ]
    hashes = _hashes(ran) if exact else _cached(ran)
    entries = await _upload(storage, *hashes, recorded=TEAM_RUN)
    rows = _Rows(monkeypatch, versions)
    if not named:
        unread = AsyncMock(return_value=("", ""))
        monkeypatch.setattr(history, "authored_hashes", unread)
    await rows.push(storage, versions[1], entries)
    first = dict(rows.job.imported_history or {})
    assert first["version"] == (1 if named else None)
    if record == "version-unproven":
        del first["exact"]
        rows.job.imported_history = first
    monkeypatch.setattr(history, "authored_hashes", authored_hashes)

    seat = TrialTeamMember(seat_name="lead", observed_cli="claude")
    stored = rows.session.scalars.side_effect
    rows.session.scalars.side_effect = lambda query: (
        [seat] if "trial_team_members" in str(query) else stored(query)
    )
    assert (await rows.push(storage, versions[1], entries))["reused"] == 1
    assert (
        seat.role,
        seat.planned_cli,
        seat.planned_model,
        seat.planned_reasoning,
    ) == (
        "orchestrator",
        "claude",
        "m",
        "high",
    )


@pytest.mark.parametrize("case", ["proven", "unknown"])
async def test_the_files_the_rows_and_the_run_read_say_one_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """One uploaded result, read back through the API as the shared fixture has it."""
    storage = LocalFileStorage(tmp_path / "cas")
    task = _folder(tmp_path / "a")
    version = await _pushed(storage, task, 1, launcher="one")
    if case == "unknown":
        (task / "tests/answer.txt").write_text("changed")
    rows = _Rows(monkeypatch, [version])
    await rows.push(storage, version, await _upload(storage, None, _hashes(task)[1]))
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
