"""An import and publication report each file-by-file pass up to its full count."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from harbor_dataset_curate_support import write_strict_harbor_tree

# Re-exported in the redundant-alias form (`x as x`) so a test parameter of the
# same name does not read as a redefinition of the import it resolves against.
from harbor_dataset_test_support import (
    CanonicalFixture,
    FailingStorage,
    ForgetfulStorage,
    PublisherFactory,
    admin_principal,
    valid_storage,
)
from harbor_dataset_test_support import canonical_app_fixture as canonical_app_fixture
from harbor_dataset_test_support import publisher_factory as publisher_factory

from ge_api.services.harbor_dataset_curate import curate_dataset
from ge_api.services.harbor_dataset_import import (
    HarborDatasetImporter,
    ImportLimits,
    ImportReport,
    LocalManifestReader,
    ManifestLocation,
)
from ge_api.services.harbor_dataset_publish import PostgresDatasetPublisher
from ge_core import publish_progress
from ge_core.publish_progress import end_pass, start_pass

LOGGER = "ge_core.publish_progress"
_LAST_LINE = re.compile(
    r"stage=(\w+) state=(done|stopped) files=(\d+)/(\d+) elapsed_s=\d+\.\d{3}$"
)


def test_curation_counts_every_converted_file_and_task(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A file shared by several tasks counts once for each task."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    source = write_strict_harbor_tree(
        tmp_path / "source", tasks=("alpha", "beta", "gamma"), shared_payload=b"w\n"
    )

    start_pass("dataset_curate", "d@1", tasks=3)
    envelope = curate_dataset(source, tmp_path / "envelope")
    end_pass()

    on_disk = sum(
        path.is_file()
        for task in (source / "tasks").iterdir()
        if task.is_dir()
        for path in task.rglob("*")
    )
    assert not envelope.manifest.conversion_failures
    assert f"state=done files={on_disk} tasks=3/3" in caplog.messages[-1]


@pytest.fixture(autouse=True)
def no_pass_left_open() -> Iterator[None]:
    """A failing test's pass is not the next test's."""
    yield
    end_pass()


@pytest.fixture
def ended(caplog: pytest.LogCaptureFixture) -> Callable[[], list[tuple[str, ...]]]:
    """Each ended pass as `(stage, state, files done, files total)`, in order."""
    caplog.set_level(logging.INFO, logger=LOGGER)
    return lambda: [
        match.groups()
        for record in caplog.records
        if record.name == LOGGER and (match := _LAST_LINE.search(record.getMessage()))
    ]


async def _import(
    fixture: CanonicalFixture,
    publisher: PostgresDatasetPublisher,
    *,
    dry_run: bool = False,
) -> ImportReport:
    """Run the real importer over `fixture` into `publisher`."""
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=ImportLimits(),
    )
    return await importer.import_harbor_dataset(
        ManifestLocation(root=fixture.root), fixture.manifest_digest, dry_run=dry_run
    )


def _manifest(fixture: CanonicalFixture) -> dict:
    """The fixture's manifest document, as it lies on disk."""
    return json.loads(
        (fixture.root / ManifestLocation(fixture.root).manifest).read_bytes()
    )


def _tree_files(fixture: CanonicalFixture) -> int:
    """Files on disk under every task and component tree the manifest names."""
    manifest = _manifest(fixture)
    trees = [task["bundle_path"] for task in manifest["tasks"]]
    trees += [app["component"]["path"] for app in manifest["apps"]]
    return sum(
        path.is_file() for tree in trees for path in (fixture.root / tree).rglob("*")
    )


async def test_every_pass_of_a_publication_ends_with_all_its_files_counted(
    canonical_app_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    ended: Callable[[], list[tuple[str, ...]]],
) -> None:
    """Five passes, each done at its total; tasks and components both count."""
    with publish_progress.record_run("canonical-publish-run") as elapsed:
        report = await _import(
            canonical_app_fixture, publisher_factory(valid_storage())
        )

    assert report.status == "accepted"
    assert [stage for stage, *_ in ended()] == [
        "import_object_check",
        "import_snapshot",
        "import_object_copy",
        "object_upload",
        "declared_objects_check",
    ]
    assert all(state == "done" and a == b for _, state, a, b in ended())
    assert set(elapsed) == {stage for stage, *_ in ended()}
    totals = {stage: int(total) for stage, _, _, total in ended()}
    declared = len(_manifest(canonical_app_fixture)["objects"])
    trees = _tree_files(canonical_app_fixture)
    assert totals["import_object_check"] == totals["declared_objects_check"] == declared
    assert totals["import_snapshot"] == trees
    assert 0 < totals["import_object_copy"] < declared
    assert totals["object_upload"] == trees + totals["import_object_copy"]


async def test_a_refused_publication_leaves_its_pass_stopped(
    canonical_app_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    ended: Callable[[], list[tuple[str, ...]]],
) -> None:
    """A declared object the store lacks stops the check short of its total."""
    absent = _manifest(canonical_app_fixture)["objects"][-1]["digest"]

    report = await _import(
        canonical_app_fixture, publisher_factory(ForgetfulStorage(absent))
    )

    assert report.status == "refused"
    stage, state, done, total = ended()[-1]
    assert (stage, state) == ("declared_objects_check", "stopped")
    assert int(done) < int(total)


async def test_a_dry_run_ends_after_the_snapshot_pass(
    canonical_app_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    ended: Callable[[], list[tuple[str, ...]]],
) -> None:
    """Nothing is left running, and nothing says it stopped."""
    report = await _import(
        canonical_app_fixture, publisher_factory(valid_storage()), dry_run=True
    )

    assert report.status == "dry_run_valid"
    assert [(stage, state) for stage, state, *_ in ended()] == [
        ("import_object_check", "done"),
        ("import_snapshot", "done"),
    ]


async def test_a_replay_logs_the_import_passes_and_uploads_nothing(
    canonical_app_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    ended: Callable[[], list[tuple[str, ...]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An identical second publication logs no upload or declared-object pass."""
    publisher = publisher_factory(valid_storage())
    assert (await _import(canonical_app_fixture, publisher)).status == "accepted"
    caplog.clear()

    report = await _import(canonical_app_fixture, publisher)

    assert report.status == "duplicate"
    assert [(stage, state) for stage, state, *_ in ended()] == [
        ("import_object_check", "done"),
        ("import_snapshot", "done"),
        ("import_object_copy", "done"),
    ]


class _RaisingSink(logging.Handler):
    """A log handler that raises on every line holding `marker`."""

    def __init__(self, marker: str) -> None:
        """Remember which lines to fail on."""
        super().__init__()
        self.marker = marker

    def emit(self, record: logging.LogRecord) -> None:
        """Fail the way a broken handler or filter does."""
        if self.marker in record.getMessage():
            raise RuntimeError("log sink exploded")


def _break_progress_log(monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
    """Make the progress logger raise on the lines holding `marker`."""
    monkeypatch.setattr(logging.getLogger(LOGGER), "handlers", [_RaisingSink(marker)])


async def test_a_publication_runs_to_the_end_when_every_progress_line_raises(
    canonical_app_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The publication is accepted although the handler fails on every line."""
    _break_progress_log(monkeypatch, "publish_progress")

    report = await _import(canonical_app_fixture, publisher_factory(valid_storage()))

    assert report.status == "accepted"


@pytest.mark.parametrize("marker", ["publish_progress", "state=stopped"])
async def test_a_raising_progress_line_masks_no_error_and_skips_no_cleanup(
    canonical_app_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    marker: str,
) -> None:
    """The storage's error is raised, the root closed and the snapshot removed."""
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    opened: list[int] = []
    closed: list[int] = []
    real_close = os.close

    class Reader(LocalManifestReader):
        """Remember the dataset root's descriptor."""

        def open_root(self, root: Path) -> int:
            """The real open, recorded."""
            opened.append(super().open_root(root))
            return opened[-1]

    def close(fd: int) -> None:
        """The real close, recorded."""
        closed.append(fd)
        real_close(fd)

    original = ConnectionResetError("the store dropped the write")
    monkeypatch.setattr(os, "close", close)
    _break_progress_log(monkeypatch, marker)
    importer = HarborDatasetImporter(
        principal=admin_principal(),
        reader=Reader(),
        publisher=publisher_factory(FailingStorage(fail_on_call=1, error=original)),
        limits=ImportLimits(),
        snapshot_parent=snapshots,
    )

    with pytest.raises(ConnectionResetError) as caught:
        await importer.import_harbor_dataset(
            ManifestLocation(root=canonical_app_fixture.root),
            canonical_app_fixture.manifest_digest,
        )

    assert caught.value is original
    assert opened[0] in closed
    assert list(snapshots.iterdir()) == []
