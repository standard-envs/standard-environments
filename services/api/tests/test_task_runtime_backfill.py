"""Offline promotion of task runtime requirements."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest

from ge_api.services import task_runtime_backfill
from ge_api.services.task_runtime import (
    DeclaredLimits,
    inspect_task_runtime,
    inspect_task_runtime_files,
)
from ge_api.services.task_runtime_backfill import (
    facts_from_storage,
)
from ge_core.layer_manifest import LayerEntry, digest_bytes, encode_layer_manifest


def _digest(seed: str) -> str:
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def _storage(payloads: dict[str, bytes]):
    """A CAS stub serving the backfill's reads from *payloads*, keyed by digest."""

    class Storage:
        """The two CAS reads the backfill makes."""

        async def get_prefix(self, digest, max_bytes):
            """The first *max_bytes* of the object under *digest*."""
            return payloads[digest][:max_bytes]

        async def get_bytes(self, digest):
            """The whole object under *digest*."""
            return payloads[digest]

    return Storage()


#: The shape of a real bundle (`apex-agents-v1.1`, read 2026-10-30), shortened.
DECLARING_TASK_TOML = """schema_version = "1.3"

[task]
name = "apex-agents-v1.1/world223-es-01-4e64f4e3"

[agent]
timeout_sec = 11700

[verifier]
environment_mode = "separate"
timeout_sec = 3600

[verifier.environment]
cpus = 4
memory_mb = 16384

[environment]
cpus = 2
memory_mb = 8192
storage_mb = 20480

[[environment.mcp_servers]]
name = "calendar"
transport = "streamable-http"
url = "http://calendar:8080/mcp"

[[environment.mcp_servers]]
name = "sheets"
transport = "streamable-http"
url = "http://sheets:8080/mcp"

[environment.env]
OPENAI_API_KEY = "${OPENAI_API_KEY:-}"
OPENAI_BASE_URL = "${OPENAI_BASE_URL:-}"
E2B_API_KEY = "${E2B_API_KEY:-}"
APEX_MODEL_EXTRA_ARGS = "${APEX_MODEL_EXTRA_ARGS:-}"
"""


def _bundle(root: Path, task_toml: str, instruction: str = "Do it.\n") -> Path:
    """A task folder holding *task_toml* and a root instruction."""
    root.mkdir()
    (root / "task.toml").write_text(task_toml)
    (root / "instruction.md").write_text(instruction)
    return root


def test_a_bundle_yields_what_it_declares(tmp_path: Path) -> None:
    """Limits, servers and secrets read from one real-shaped task.toml."""
    root = _bundle(tmp_path / "task", DECLARING_TASK_TOML)

    assert inspect_task_runtime(root).declared_limits == DeclaredLimits(
        declared_agent_timeout_sec=11700,
        declared_cpus=2,
        declared_memory_mb=8192,
        declared_gpus=None,
        declared_mcp_servers=2,
        declared_env_names=["E2B_API_KEY"],
        declared_instruction_bytes=7,
    )


@pytest.mark.parametrize(
    ("steps", "total"),
    [
        (
            '[[steps]]\nname = "turn1"\n[steps.verifier.env]\nTURN = "turn1"\n'
            '[[steps]]\nname = "turn2"\n[steps.verifier.env]\nTURN = "turn2"\n',
            1200,
        ),
        (
            '[[steps]]\nname = "a"\n[steps.agent]\ntimeout_sec = 100\n'
            '[[steps]]\nname = "b"\n',
            700,
        ),
    ],
)
def test_a_multi_step_task_declares_its_total_agent_seconds(
    tmp_path: Path, steps: str, total: int
) -> None:
    """Harbor runs steps in turn, each on its own clock or the root's."""
    root = _bundle(tmp_path / "task", f"[agent]\ntimeout_sec = 600\n{steps}")

    assert (
        inspect_task_runtime(root).declared_limits.declared_agent_timeout_sec == total
    )


def test_a_bundle_declaring_nothing_leaves_its_limits_null(tmp_path: Path) -> None:
    """An undeclared limit stays unknown, and no servers or secrets are facts."""
    root = _bundle(tmp_path / "task", '[task]\nname = "example/bare"\n')

    assert inspect_task_runtime(root).declared_limits == DeclaredLimits(
        declared_mcp_servers=0,
        declared_env_names=[],
        declared_instruction_bytes=7,
    )


def test_a_task_harbor_would_refuse_still_indexes_its_other_facts(
    tmp_path: Path,
) -> None:
    """Indexing never fails an upload over a limit Harbor would reject at run time."""
    root = _bundle(
        tmp_path / "task",
        '[environment]\ncpus = "many"\n[environment.env]\nA = "${B}"\n',
    )

    assert inspect_task_runtime(root).declared_limits == DeclaredLimits(
        declared_env_names=["B"], declared_instruction_bytes=7
    )


async def test_instruction_size_comes_from_the_manifest_alone() -> None:
    """A multi-step task reports its first declared step, and an instruction past the
    2 MiB read limit still indexes because its bytes are never fetched."""
    task_toml = (
        b'[task]\nname = "aspi/workspace"\n'
        b'[[steps]]\nname = "turn2"\n[[steps]]\nname = "turn1"\n'
    )
    too_big = 3 * 1024 * 1024
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            ),
            LayerEntry(
                path="steps/turn1/instruction.md", digest=_digest("one"), size=too_big
            ),
            LayerEntry(
                path="steps/turn2/instruction.md", digest=_digest("two"), size=9
            ),
        ]
    )
    archive = digest_bytes(manifest)
    storage = _storage({archive: manifest, digest_bytes(task_toml): task_toml})

    runtime, _ = await facts_from_storage(storage, archive)

    assert runtime.declared_limits.declared_instruction_bytes == too_big


async def test_legacy_tarball_is_refused_by_name_without_a_read() -> None:
    import pytest

    from ge_core.bundle import LegacyTarballBundle

    archive_digest = _digest("legacy-archive")

    class Storage:
        async def get_prefix(self, digest, max_bytes):
            assert (digest, max_bytes) == (archive_digest, 1)
            return b"\x1f"

        async def get_bytes(self, _digest):
            raise AssertionError("legacy archive was read")

    with pytest.raises(LegacyTarballBundle, match="restore-layered"):
        await facts_from_storage(Storage(), archive_digest)


def test_unknown_verifier_mode_indexes_as_ineligible_shared_mode() -> None:
    runtime = inspect_task_runtime_files(
        '[verifier]\nenvironment_mode = "future-mode"\n',
        {},
    )

    assert runtime.verifier_environment_mode == "shared"


async def test_the_case_key_is_parsed_off_the_event_loop(monkeypatch) -> None:
    """Review (PR 1712): `_case_key` parses the whole task.toml, which dataset import
    lets grow with its step list, so the backfill reads it in a worker thread."""
    task_toml = b'[task]\nname = "aspi/workspace"\n[metadata]\ncase = "c1"\n'
    manifest = encode_layer_manifest(
        [
            LayerEntry(
                path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
            )
        ]
    )
    archive = digest_bytes(manifest)
    storage = _storage({archive: manifest, digest_bytes(task_toml): task_toml})
    threads = []
    parse = task_runtime_backfill._case_key

    def recording(root):
        """Record the thread the case key is read on, then read it."""
        threads.append(threading.get_ident())
        return parse(root)

    monkeypatch.setattr(task_runtime_backfill, "_case_key", recording)
    _, case = await facts_from_storage(storage, archive)

    assert case == "c1"
    assert threads and threads[0] != threading.get_ident()


async def test_stored_team_backfill_recovers_launcher(monkeypatch) -> None:
    """Repair pre-tag versions from the existing admission view."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_api.services import canonical_task_counts

    task_toml = b'[task]\nname = "a/b"\n[[metadata.team.members]]\nname="a"\ncli="b"'
    entry = LayerEntry(
        path="task.toml", digest=digest_bytes(task_toml), size=len(task_toml)
    )
    manifest = encode_layer_manifest([entry])
    archive = digest_bytes(manifest)
    storage = _storage({archive: manifest, digest_bytes(task_toml): task_toml})
    version = Task(task_id=uuid4(), archive_digest=archive, tags=["prior"])
    session = AsyncMock()
    session.scalars.return_value = [version]
    lock = AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_member_readiness", AsyncMock()
    )
    ask = AsyncMock()
    monkeypatch.setattr(task_runtime_backfill, "ask_task_modes", ask)
    report = await task_runtime_backfill.backfill_task_runtime(
        session, storage, force=True
    )
    assert not report.failures
    ask.assert_awaited_once_with(session, {version.task_id})
    lock.assert_awaited_once_with(session, tasks=[version.task_id], families=())
    assert version.tags == ["prior", "team-harness"]


async def test_default_backfill_selects_pre_team_revision():
    """Include rows already indexed before the team marker was introduced."""
    from unittest.mock import AsyncMock

    from sqlalchemy.dialects import postgresql

    session = AsyncMock()
    session.scalars.return_value = []
    await task_runtime_backfill.backfill_task_runtime(session, AsyncMock())
    stmt = session.scalars.await_args.args[0]
    sql = str(
        stmt.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "runtime_index_revision IS DISTINCT FROM 3" in sql


async def test_a_version_that_gains_a_case_closes_its_open_pages(monkeypatch):
    """Only a caseless version that gains a case leaves `public_history`, so only its
    pages lose their open key; one that keeps, changes or clears its case does not."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_api.services import canonical_task_counts
    from ge_api.services.task_runtime import TaskRuntimeRequirements

    before = {"gains": None, "stays": None, "changes": "old", "clears": "old"}
    after = {"gains": "new", "stays": None, "changes": "new", "clears": None}
    versions = {
        name: Task(task_id=uuid4(), archive_digest=name, case_key=case, tags=[])
        for name, case in before.items()
    }
    session = AsyncMock()
    session.scalars.return_value = list(versions.values())
    runtime = TaskRuntimeRequirements("shared", False, ())

    async def facts(_storage, digest):
        """The stored bundle's runtime facts beside the case it now names."""
        return runtime, after[digest]

    monkeypatch.setattr(task_runtime_backfill, "facts_from_storage", facts)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_member_readiness", AsyncMock()
    )
    close = AsyncMock()
    monkeypatch.setattr(task_runtime_backfill, "close_task_pages", close)
    report = await task_runtime_backfill.backfill_task_runtime(session, AsyncMock())
    assert report.updated == len(versions)
    assert {name: task.case_key for name, task in versions.items()} == after
    close.assert_awaited_once_with(session, [versions["gains"].task_id])


async def test_only_a_version_whose_steps_moved_asks_for_its_datasets(monkeypatch):
    """An unread version that has no steps still declares what it did, so a pass over
    the whole catalog asks for no needless rebuild."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.db.tables import Task
    from ge_api.services import canonical_task_counts
    from ge_api.services.task_runtime import TaskRuntimeRequirements

    before = {"gains": None, "loses": True, "keeps": True, "reads none": None}
    after = {"gains": True, "loses": False, "keeps": True, "reads none": False}
    versions = {
        name: Task(
            task_id=uuid4(),
            archive_digest=name,
            tags=[],
            runtime_has_explicit_steps=steps,
        )
        for name, steps in before.items()
    }
    session = AsyncMock()
    session.scalars.return_value = list(versions.values())

    async def facts(_storage, digest):
        """The stored bundle's step flag."""
        return TaskRuntimeRequirements("shared", after[digest], ()), None

    monkeypatch.setattr(task_runtime_backfill, "facts_from_storage", facts)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_member_readiness", AsyncMock()
    )
    ask = AsyncMock()
    monkeypatch.setattr(task_runtime_backfill, "ask_task_modes", ask)
    await task_runtime_backfill.backfill_task_runtime(session, AsyncMock())
    moved = {versions[name].task_id for name in ("gains", "loses")}
    ask.assert_awaited_once_with(session, moved)
