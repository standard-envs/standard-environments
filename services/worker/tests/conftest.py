"""Worker test configuration.

The worker writes into the API's schema, so it is tested against the API's
fixtures. A second, subtly different setup here would prove nothing about the
rows the worker actually produces.
"""

from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from ge_api.db.tables import JobSubmission
from ge_api.testing import (  # noqa: F401 -- re-exported as fixtures
    _reset_settings_cache,
    anyio_backend,
    api_app,
    bundle_dir,
    bundle_storage,
    client,
    database_url,
    engine,
    isolated_engine,
    migrated_database,
    pass_gate,
    published_corpus_images,
    session,
    users,
)
from ge_core.config import RunnerEnvironment

# Armed only while a worker test runs, so a sibling suite in one session is not judged.
_ref_guard = SimpleNamespace(armed=False)


def pytest_configure(config: pytest.Config) -> None:
    """Register the marker a test uses to write an undecodable gcpbatch ref."""
    config.addinivalue_line(
        "markers", "corrupt_gcpbatch_ref: writes an undecodable gcpbatch ref on purpose"
    )


def _decode_gcpbatch_ref(kind: str, ref: str) -> None:
    """Read a gcpbatch row's ref with the decoder production uses for its kind."""
    from ge_core.adapters.gcp_batch_runner import _parse_handle
    from ge_core.plugins.registry import plugin_for
    from ge_core.plugins.skill2env.contracts import GENERATION_KIND
    from ge_core.plugins.skill2env.gcp_runner import ConversionHandle

    # A creation kind's own runner reads its rows; a new kind needs its reader here.
    readers = {GENERATION_KIND: ConversionHandle.model_validate_json}
    if plugin_for(kind) is None:
        _parse_handle(ref, "external_ref")
    elif kind in readers:
        readers[kind](ref)
    else:
        # `Failed` is not an `Exception`, so the guard's handler cannot relabel it
        # as a bad ref.
        pytest.fail(f"creation kind {kind!r} has no gcpbatch ref reader; add one above")


# ORM writes only: a bulk `sa.update` may set a ref without naming the row's lane,
# so only a database trigger could judge it.
@event.listens_for(JobSubmission, "before_insert")
@event.listens_for(JobSubmission, "before_update")
def _refuse_undecodable_gcpbatch_ref(
    _mapper: object, _connection: object, job: JobSubmission
) -> None:
    """Refuse a gcpbatch row whose ref its production reader cannot decode, so
    fixtures match what production writes (Tests rule 3)."""
    # A queued row has no ref, so nothing to decode; a row flipped to gcpbatch by hand
    # while holding a plain ref is refused at its next flush, which is the guard's job.
    if not _ref_guard.armed or job.external_ref is None:
        return
    if job.environment != RunnerEnvironment.GCPBATCH:
        return
    # Both decoders raise a ValueError; any other error is the guard's own and surfaces.
    try:
        _decode_gcpbatch_ref(job.kind, job.external_ref)
    except ValueError as exc:
        raise AssertionError(
            f"job {job.job_id}: external_ref {job.external_ref[:60]!r} on a gcpbatch "
            f"row is not a handle production can decode ({exc}); build it with "
            "ge_worker.testing.batch_handle_json"
        ) from exc


@pytest.fixture(autouse=True)
def gcpbatch_ref_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    """Arm the ref guard for each worker test unless it carries `corrupt_gcpbatch_ref`,
    and disarm it after."""
    marker = request.node.get_closest_marker("corrupt_gcpbatch_ref")
    _ref_guard.armed = marker is None
    yield
    _ref_guard.armed = False


class _Wakes(list[str]):
    """The addresses a test's launches asked to wake, beside the real starter."""

    real: Callable[[str], None]


@pytest.fixture(autouse=True)
def gateway_wakes(monkeypatch: pytest.MonkeyPatch) -> _Wakes:
    """Keep launches off the network: record each gateway wake-up, send none."""
    from ge_worker import service

    woken = _Wakes()
    woken.real = service.wake_gateway_at_launch
    monkeypatch.setattr(service, "wake_gateway_at_launch", woken.append)
    return woken


@pytest.fixture
async def cleanup_asks():
    """Record each gateway cleanup ask the worker's commits send."""
    from ge_api.services.gateway_cleanup import set_gateway_cleanup_starter

    asked: list[int] = []

    async def start() -> None:
        """Record one ask."""
        asked.append(1)

    set_gateway_cleanup_starter(start)
    yield asked
    set_gateway_cleanup_starter(None)
