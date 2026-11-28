"""One fail-closed storage query over every digest declared by the manifest."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import NoReturn
from unittest.mock import AsyncMock

import pytest
from harbor_dataset_test_support import (
    PublisherFactory,
    RecordingStorage,
    admin_principal,
    canonical_publication_count,
    import_attempt_rows,
    imported_task_count,
    valid_storage,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import publisher_factory as publisher_factory
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import harbor_dataset_publish
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    PublicationRefused,
)
from ge_core.adapters.local_storage import LocalFileStorage


class PresenceStorage:
    """Record exactly which digests the publisher asked the store to check."""

    def __init__(self, answer: bool | OSError) -> None:
        """Return or raise the supplied answer after recording the query."""
        self.answer = answer
        self.queries: list[list[str]] = []

    async def all_exist(self, digests: Sequence[str]) -> bool:
        """Answer one whole-set presence query."""
        self.queries.append(list(digests))
        if isinstance(self.answer, OSError):
            raise self.answer
        return self.answer


def _no_session() -> NoReturn:
    """The presence check never opens a session."""
    raise AssertionError("the presence check opened a session")


def _publisher(store: PresenceStorage) -> PostgresDatasetPublisher:
    """Use a store that exposes only the full-set query."""
    return PostgresDatasetPublisher(
        principal=admin_principal(),
        storage=store,  # type: ignore[arg-type]
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )


async def test_checks_all_declared_digests_in_one_query(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """An object can be declared without being a standalone upload."""
    store = PresenceStorage(True)
    expected = [record.digest for record in canonical_import.manifest.objects]
    standalone = {item.record.digest for item in canonical_import.objects}
    assert set(expected) - standalone

    await _publisher(store)._require_declared_objects_present(canonical_import)

    assert store.queries == [expected]


async def test_absent_digest_refuses_a_publication(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """A missing object is a storage conflict."""
    with pytest.raises(PublicationRefused) as refused:
        await _publisher(PresenceStorage(False))._require_declared_objects_present(
            canonical_import
        )

    assert refused.value.code == "publication_conflict"
    assert refused.value.kind == "storage"


@pytest.mark.parametrize("in_place", [False, True], ids=["replaced", "rewritten"])
async def test_same_size_local_replacement_after_verification_refuses(
    canonical_import: ValidatedDatasetImport,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_place: bool,
) -> None:
    """The final sparse gate detects new bytes after the carried body verifies."""
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_bytes(b"good")
    record = canonical_import.manifest.objects[0].model_copy(
        update={"digest": stored.digest, "size_bytes": stored.size_bytes}
    )
    validated = replace(
        canonical_import,
        manifest=canonical_import.manifest.model_copy(update={"objects": (record,)}),
        sparse=True,
        carried_digests=frozenset({stored.digest}),
    )
    publisher = PostgresDatasetPublisher(
        principal=admin_principal(),
        storage=storage,
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )
    path = storage._path_for(stored.digest)
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(b"evil")
    # An old write time, so an in-place rewrite moves it on any clock granularity.
    path.chmod(0o644)
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    verify_reader = harbor_dataset_publish.verify_reader

    async def replace_after_verifying(open_reader):
        """Put other bytes of the same size at the digest, by swap or rewrite."""
        await verify_reader(open_reader)
        if in_place:
            path.write_bytes(b"evil")
        else:
            replacement.replace(path)

    monkeypatch.setattr(
        harbor_dataset_publish, "verify_reader", replace_after_verifying
    )
    with pytest.raises(PublicationRefused) as refused:
        await publisher._require_declared_objects_present(validated)

    assert refused.value.code == "publication_conflict"
    assert path.read_bytes() == b"evil"


async def test_unconfirmed_presence_surfaces_as_the_original_storage_error(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """An incomplete or failed provider response reaches the caller as an error."""
    failure = OSError("injected batch failure")
    with pytest.raises(OSError) as raised:
        await _publisher(PresenceStorage(failure))._require_declared_objects_present(
            canonical_import
        )

    assert raised.value is failure


@pytest.mark.parametrize(
    "failure",
    [OSError("incomplete batch"), ConnectionError("provider connection lost")],
)
async def test_failed_presence_leaves_no_publication_rows(
    canonical_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
    session: AsyncSession,
    failure: OSError,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inconclusive batch stops before the publication transaction."""

    class BrokenStore(RecordingStorage):
        """Upload normally but fail the subsequent presence gate."""

        async def all_exist(
            self,
            digests: Sequence[str],
            *,
            expected_sizes: Mapping[str, int] | None = None,
        ) -> bool:
            """Raise the simulated provider failure."""
            assert digests
            raise failure

    storage = BrokenStore(valid_storage())
    publisher = publisher_factory(storage)
    write = AsyncMock(wraps=publisher._publish_locked)
    monkeypatch.setattr(publisher, "_publish_locked", write)

    with pytest.raises(type(failure)) as raised:
        await publisher.publish(canonical_import)

    assert raised.value is failure
    write.assert_not_awaited()
    assert storage.calls
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0
    assert await import_attempt_rows(session, canonical_import.manifest_digest) == ()
