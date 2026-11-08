"""The publisher checks that the store holds every declared object, concurrently.

No database: the check reads only the manifest's digests, so the store is a fake."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import NoReturn

import pytest
from harbor_dataset_test_support import admin_principal, digest_bytes
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import

from ge_api.services.harbor_dataset_import import ObjectRecord, ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    PublicationRefused,
)

#: Seconds a test waits for the check to put its calls in flight before failing.
SATURATION_DEADLINE = 5


class HeldStore:
    """A store whose `exists` counts calls in flight, yielding once or holding each.

    With `hold` set a call waits in `held` for the test's answer; else it says yes
    unless the digest is in `missing`.
    """

    def __init__(self, bound: int, *, hold: bool = False) -> None:
        """A store reporting `bound` as its `upload_concurrency`."""
        self.upload_concurrency = bound
        self.hold = hold
        self.held: dict[str, asyncio.Future[bool]] = {}
        self.missing: set[str] = set()
        self.saturated = asyncio.Event()
        self.started = 0
        self.in_flight = 0
        self.peak = 0
        self.cancelled = 0

    async def exists(self, digest: str) -> bool:
        """Count the call, then answer at once or wait for the test's answer."""
        self.started += 1
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            if not self.hold:
                await asyncio.sleep(0)
                return digest not in self.missing
            answer = asyncio.get_running_loop().create_future()
            self.held[digest] = answer
            if self.in_flight == self.upload_concurrency:
                self.saturated.set()
            return await answer
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.in_flight -= 1

    async def saturate(self) -> None:
        """Wait until `upload_concurrency` calls are held, or fail the test."""
        try:
            async with asyncio.timeout(SATURATION_DEADLINE):
                await self.saturated.wait()
        except TimeoutError:
            pytest.fail(
                f"{self.in_flight} calls in flight, wanted {self.upload_concurrency}"
            )


def _no_session() -> NoReturn:
    """The presence check never opens a session."""
    raise AssertionError("the presence check opened a session")


def _publisher(store: HeldStore) -> PostgresDatasetPublisher:
    """A publisher over *store*, as the presence check needs it: no session."""
    return PostgresDatasetPublisher(
        principal=admin_principal(),
        storage=store,  # type: ignore[arg-type]
        session_scope=_no_session,
        allow_legacy_unclassified=True,
    )


def _declaring(base: ValidatedDatasetImport, count: int) -> ValidatedDatasetImport:
    """The fixture import with `count` declared objects, each a real record."""
    objects = [
        ObjectRecord(
            digest=digest_bytes(f"declared object {index}".encode()),
            size_bytes=1,
            content_type=None,
            kind="blob",
        )
        for index in range(count)
    ]
    return dataclasses.replace(
        base, manifest=base.manifest.model_copy(update={"objects": objects})
    )


def _digests(validated: ValidatedDatasetImport) -> list[str]:
    """The declared digests, in manifest order."""
    return [record.digest for record in validated.manifest.objects]


def _stray_tasks() -> list[asyncio.Task[object]]:
    """Every task still alive besides the running test."""
    return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]


@pytest.mark.parametrize("bound", [4, 32])
async def test_checks_run_in_parallel_up_to_the_upload_concurrency_bound(
    canonical_import: ValidatedDatasetImport, bound: int
) -> None:
    """Calls overlap up to the bound and no further, and every digest is asked."""
    store = HeldStore(bound)

    await _publisher(store)._require_declared_objects_present(
        _declaring(canonical_import, 100)
    )

    assert store.started == 100
    assert store.peak == bound


async def test_only_the_bound_is_started_before_any_answer(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """Work is created lazily: 4 calls start for 40 declared objects, not 40."""
    store = HeldStore(4, hold=True)
    validated = _declaring(canonical_import, 40)
    check = asyncio.create_task(
        _publisher(store)._require_declared_objects_present(validated)
    )
    await store.saturate()

    assert store.started == 4
    assert sorted(store.held) == sorted(_digests(validated)[:4])
    store.hold = False
    for answer in store.held.values():
        answer.set_result(True)
    await asyncio.wait_for(check, SATURATION_DEADLINE)
    assert store.started == 40
    assert store.peak == 4


async def test_one_missing_digest_refuses_and_cancels_the_calls_in_flight(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """The first absent digest refuses with `publication_conflict`, siblings stopped."""
    store = HeldStore(4, hold=True)
    validated = _declaring(canonical_import, 40)
    check = asyncio.create_task(
        _publisher(store)._require_declared_objects_present(validated)
    )
    await store.saturate()

    store.held[_digests(validated)[1]].set_result(False)
    with pytest.raises(PublicationRefused) as refused:
        await check

    assert refused.value.code == "publication_conflict"
    assert refused.value.kind == "storage"
    assert store.cancelled == 3
    assert store.started == 4
    assert store.in_flight == 0
    assert _stray_tasks() == []


async def test_a_storage_error_surfaces_alone_not_as_an_exception_group(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """One call's transient error reaches the caller as itself, siblings stopped."""
    store = HeldStore(4, hold=True)
    validated = _declaring(canonical_import, 40)
    check = asyncio.create_task(
        _publisher(store)._require_declared_objects_present(validated)
    )
    await store.saturate()

    failure = OSError("injected storage failure")
    store.held[_digests(validated)[2]].set_exception(failure)
    with pytest.raises(OSError) as raised:
        await check

    assert raised.value is failure
    assert store.cancelled == 3
    assert _stray_tasks() == []


async def test_an_absent_digest_after_the_first_wave_still_refuses(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """The last of 40 digests, reached only after the first wave, is still checked."""
    store = HeldStore(4)
    validated = _declaring(canonical_import, 40)
    store.missing = {_digests(validated)[-1]}

    with pytest.raises(PublicationRefused) as refused:
        await _publisher(store)._require_declared_objects_present(validated)

    assert refused.value.code == "publication_conflict"
    assert store.started == 40
    assert _stray_tasks() == []


async def test_a_refusal_wins_over_a_storage_error_answered_with_it(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """An absent digest and a storage error landing together surface as the refusal."""
    store = HeldStore(4, hold=True)
    validated = _declaring(canonical_import, 40)
    check = asyncio.create_task(
        _publisher(store)._require_declared_objects_present(validated)
    )
    await store.saturate()

    digests = _digests(validated)
    store.held[digests[0]].set_exception(OSError("injected storage failure"))
    store.held[digests[1]].set_result(False)
    with pytest.raises(PublicationRefused) as refused:
        await check

    assert refused.value.code == "publication_conflict"
    assert _stray_tasks() == []


async def test_an_empty_declared_list_makes_no_calls(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """Nothing declared means nothing asked, and nothing is left running."""
    store = HeldStore(4)

    await _publisher(store)._require_declared_objects_present(
        _declaring(canonical_import, 0)
    )

    assert store.started == 0
    assert _stray_tasks() == []


async def test_a_list_shorter_than_the_bound_is_checked_all_at_once(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """Three declared objects under a bound of eight overlap as three calls."""
    store = HeldStore(8)

    await _publisher(store)._require_declared_objects_present(
        _declaring(canonical_import, 3)
    )

    assert store.started == 3
    assert store.peak == 3
    assert _stray_tasks() == []


async def test_cancelling_mid_check_leaves_no_call_running(
    canonical_import: ValidatedDatasetImport,
) -> None:
    """Cancelling the caller cancels every call in flight and leaves no task."""
    store = HeldStore(4, hold=True)
    check = asyncio.create_task(
        _publisher(store)._require_declared_objects_present(
            _declaring(canonical_import, 40)
        )
    )
    await store.saturate()

    check.cancel()
    with pytest.raises(asyncio.CancelledError):
        await check

    assert store.cancelled == 4
    assert store.in_flight == 0
    assert _stray_tasks() == []
