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




