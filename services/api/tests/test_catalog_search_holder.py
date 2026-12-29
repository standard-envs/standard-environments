"""Each API process serves the newest stored index, swaps without failing a search in
flight, and has no fallback when there is nothing to serve."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from ge_api.services import catalog_search
from ge_api.services.catalog_search import (
    BODY,
    CatalogIndexWriter,
    CatalogQuery,
    CatalogSearchHolder,
    CatalogSearchUnavailable,
    SearchScope,
    matching_task_ids,
    set_catalog_search,
)

_QUERY = CatalogQuery(("word",), SearchScope.BUILDER_TASKS)


class _Sessions:
    """Stands in for the sessionmaker: answers which version is newest."""

    def __init__(self) -> None:
        """Nothing is stored yet."""
        self.digest: str | None = None

    def __call__(self) -> _Sessions:
        """Open a session."""
        return self

    async def __aenter__(self) -> _Sessions:
        """Enter the session."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Leave the session."""

    async def scalar(self, _statement: object) -> str | None:
        """The newest digest."""
        return self.digest


class _Storage:
    """Stands in for the CAS: each digest is a folder of index files."""

    def __init__(self, root: Path) -> None:
        """Keep versions under *root*."""
        self.root = root
        self.broken = False

    def version(self, digest: str, tasks: int) -> None:
        """Store a version with *tasks* matching tasks."""
        writer = CatalogIndexWriter(self.root / digest, [(uuid4(), "b")], [])
        for _ in range(tasks):
            writer.add(uuid4(), {BODY: "word"}, (), {}, (0,))
        writer.close()

    async def extract_dir(self, digest: str, target: Path) -> None:
        """Copy the version, or fail as an unreachable bucket does."""
        if self.broken:
            raise OSError("bucket unreachable")
        shutil.copytree(self.root / digest, target, dirs_exist_ok=True)


class _Asks:
    """Counts how often a build was asked for, and can fail."""

    def __init__(self) -> None:
        """No asks yet."""
        self.count = 0
        self.failures = 0

    async def __call__(self) -> None:
        """One ask."""
        self.count += 1
        if self.failures:
            self.failures -= 1
            raise OSError("Temporal unreachable")


class _Owed:
    """Answers whether a build is owed, and can fail."""

    def __init__(self, answer: bool = True) -> None:
        """Owe a build unless told otherwise."""
        self.answer = answer
        self.checks = 0
        self.failures = 0

    async def __call__(self) -> bool:
        """One check."""
        self.checks += 1
        if self.failures:
            self.failures -= 1
            raise OSError("database unreachable")
        return self.answer


@pytest.fixture
def parts(tmp_path: Path, monkeypatch):
    """A holder and its stand-ins, serving for this test only."""
    monkeypatch.setattr(catalog_search, "_RETRY_DELAYS", (0.0,))
    sessions, storage, asks = _Sessions(), _Storage(tmp_path / "cas"), _Asks()
    holder = CatalogSearchHolder(sessions, storage, tmp_path / "live", asks, _Owed())
    set_catalog_search(holder)
    yield holder, sessions, storage, asks
    set_catalog_search(None)


async def _settled(holder: CatalogSearchHolder) -> None:
    """Let passes the holder started run to their end."""
    for pass_ in (holder._loader, holder._checker, holder._asker):
        while pass_._task is not None and not pass_._task.done():
            await asyncio.sleep(0)


async def test_no_version_means_unavailable_and_no_fallback(parts) -> None:
    """Covers AE5: a search gets a 503, and nothing reaches Postgres to scan."""
    holder, *_ = parts
    await holder.start()
    with pytest.raises(CatalogSearchUnavailable) as raised:
        await matching_task_ids(_QUERY)
    assert raised.value.status_code == 503


async def test_a_restart_leaves_one_extracted_copy(parts, tmp_path) -> None:
    """A local `--reload` restarts often, and `.ge-data` outlives the process."""
    holder, sessions, storage, _ = parts
    storage.version("sha256:one", 1)
    sessions.digest = "sha256:one"
    await holder.start()
    await _settled(holder)

    restarted = CatalogSearchHolder(
        sessions, storage, tmp_path / "live", _Asks(), _Owed()
    )
    await restarted.start()
    await _settled(restarted)

    assert len(list((tmp_path / "live").iterdir())) == 1


async def test_leftovers_are_gone_before_any_notice_can_start_a_load(tmp_path) -> None:
    """LISTEN is live before `start`, so the sweep has to come before it."""
    leftover = tmp_path / "live" / "old"
    leftover.mkdir(parents=True)

    CatalogSearchHolder(
        _Sessions(), _Storage(tmp_path / "cas"), tmp_path / "live", _Asks(), _Owed()
    )

    assert not leftover.exists()


async def test_a_slow_first_load_cannot_replace_a_newer_version(parts) -> None:
    """A ready notice during the first download must leave the newest one served.

    The newer download does not start while the older one is still open.
    """
    holder, sessions, storage, _ = parts
    storage.version("sha256:old", 1)
    storage.version("sha256:new", 2)
    sessions.digest = "sha256:old"
    arrived, release = asyncio.Event(), asyncio.Event()
    newer_waiting = asyncio.Event()
    current = 0
    peak = 0
    extract = storage.extract_dir
    real_acquire = holder._loading.acquire

    async def acquire() -> bool:
        """The second load reaches the lock while the first download is open."""
        if holder._loading.locked():
            newer_waiting.set()
        return await real_acquire()

    holder._loading.acquire = acquire

    async def slow_old_version(digest: str, target: Path) -> None:
        """Hold the old download open and count a second one that starts with it."""
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        try:
            if current > 1:
                newer_waiting.set()
            if digest == "sha256:old":
                arrived.set()
                await release.wait()
            await extract(digest, target)
        finally:
            current -= 1

    storage.extract_dir = slow_old_version
    starting = asyncio.create_task(holder.start())
    await arrived.wait()
    sessions.digest = "sha256:new"
    holder.receive_ready(None, 0, "", "")
    await newer_waiting.wait()
    release.set()
    await starting
    await _settled(holder)

    assert peak == 1
    assert holder.index.digest == "sha256:new"


async def test_no_holder_at_all_is_unavailable() -> None:
    """A process that never started serving answers the same way."""
    set_catalog_search(None)
    with pytest.raises(CatalogSearchUnavailable):
        await matching_task_ids(_QUERY)


async def test_start_loads_what_is_stored_and_asks_for_an_owed_build(parts) -> None:
    """A notice sent while no API was up is gone, so a start asks for what is owed."""
    holder, sessions, storage, asks = parts
    storage.version("v1", 2)
    sessions.digest = "v1"
    await holder.start()
    await _settled(holder)
    assert len(await matching_task_ids(_QUERY)) == 2
    assert asks.count == 1


async def test_a_ready_notice_swaps_and_a_running_search_finishes_on_the_old_files(
    parts,
) -> None:
    """R15: the old copy's files are removed, and whoever holds it still reads them."""
    holder, sessions, storage, _ = parts
    storage.version("v1", 1)
    sessions.digest = "v1"
    await holder.start()
    running = holder.index
    storage.version("v2", 3)
    sessions.digest = "v2"
    holder.receive_ready(None, 0, "ch", "v2")
    await _settled(holder)
    assert not running.path.exists()
    assert len(running.task_ids(_QUERY)) == 1
    assert len(await matching_task_ids(_QUERY)) == 3


async def test_a_failed_download_keeps_serving_the_old_version(parts) -> None:
    """R13 is only for having nothing: a bad new version must not take search down."""
    holder, sessions, storage, _ = parts
    storage.version("v1", 1)
    sessions.digest = "v1"
    await holder.start()
    storage.broken = True
    storage.version("v2", 3)
    sessions.digest = "v2"
    holder.receive_ready(None, 0, "ch", "v2")
    await asyncio.sleep(0.05)
    assert len(await matching_task_ids(_QUERY)) == 1
    storage.broken = False
    await _settled(holder)
    assert len(await matching_task_ids(_QUERY)) == 3


async def test_a_start_or_reconnect_with_nothing_owed_asks_for_no_build(parts) -> None:
    """STA-1573: every release rebuilt an unchanged catalog on the new worker."""
    holder, sessions, storage, asks = parts
    holder._build_owed.answer = False
    storage.version("v1", 1)
    sessions.digest = "v1"
    await holder.start()
    await _settled(holder)
    holder.resync()
    await _settled(holder)
    assert holder._build_owed.checks == 2
    assert asks.count == 0
    assert len(await matching_task_ids(_QUERY)) == 1


async def test_a_failed_check_retries_until_it_answers(parts) -> None:
    """A start that could not read the marks must not leave an owed build unasked."""
    holder, *_, asks = parts
    holder._build_owed.failures = 2
    await holder.start()
    await _settled(holder)
    assert asks.count == 1


async def test_a_change_notice_asks_without_a_check(parts) -> None:
    """A `NOTIFY` sent by hand leaves no mark and still has to rebuild."""
    holder, *_, asks = parts
    holder._build_owed.answer = False
    holder.receive_changed(None, 0, "ch", "")
    await _settled(holder)
    assert asks.count == 1


async def test_a_reconnect_rereads_the_version_and_asks_for_an_owed_build(
    parts,
) -> None:
    """Either notice may have been lost while LISTEN was down."""
    holder, sessions, storage, asks = parts
    await holder.start()
    await _settled(holder)
    storage.version("v1", 1)
    sessions.digest = "v1"
    holder.resync()
    await _settled(holder)
    assert len(await matching_task_ids(_QUERY)) == 1
    assert asks.count == 2


async def test_a_failed_ask_retries_until_it_lands(parts) -> None:
    """A lost ask would leave search stale with no later event to fix it."""
    holder, *_, asks = parts
    asks.failures = 2
    holder.receive_changed(None, 0, "ch", "")
    await _settled(holder)
    assert asks.count == 3


async def test_changes_before_a_pass_starts_share_it(parts) -> None:
    """Notices that arrive before the pass runs are covered by that pass."""
    holder, *_, asks = parts
    for _ in range(5):
        holder.receive_changed(None, 0, "ch", "")
    await _settled(holder)
    assert asks.count == 1


async def test_changes_during_a_pass_cost_exactly_one_more(parts) -> None:
    """A change after the ask went out needs another; a burst of them needs one."""
    holder, *_, asks = parts
    started, release = asyncio.Event(), asyncio.Event()
    original = holder._asker._work

    async def held() -> None:
        """Count the ask, then wait to be let go."""
        await original()
        started.set()
        await release.wait()

    holder._asker._work = held
    holder.receive_changed(None, 0, "ch", "")
    await started.wait()
    for _ in range(5):
        holder.receive_changed(None, 0, "ch", "")
    release.set()
    await _settled(holder)
    assert asks.count == 2
