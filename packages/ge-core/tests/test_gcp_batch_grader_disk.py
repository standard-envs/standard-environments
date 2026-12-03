"""A Batch grader's boot disk holds the agent tree it stores twice, sized from the
tree's manifest at advance, at a regrade-only submit and in a group's kept need."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_gcp_batch_runner import TWO_REGIONS

from ge_core.gcp_batch.client import SUCCEEDED
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.gcp_batch.manifest import (
    TASK_PATH_SCHEME,
    BatchPhase,
    done_object,
    manifest_object,
)
from ge_core.gcp_batch.placement import BOOT_DISK_METRIC
from ge_core.gcp_batch.shape import GIB
from ge_core.gcp_batch.testing import Harness, batch_settings
from ge_core.layer_manifest import (
    REGULAR_MODE,
    LayerEntry,
    decode_layer_manifest,
    encode_layer_manifest,
)
from ge_core.ports.runner import JobSpec


async def _stored_tree(h: Harness, size: int) -> str:
    """A tree in the shared CAS whose one file the manifest records at *size* bytes."""
    entry = LayerEntry(
        path="app/frames.bin", digest="sha256:" + "f" * 64, size=size, mode=REGULAR_MODE
    )
    return (await h.tree_cas.put_bytes(encode_layer_manifest([entry]))).digest


@pytest.mark.parametrize(
    ("tree_bytes", "grader_disk"),
    [(400 * 1024**2, 51), (120 * GIB, 290), (400 * GIB, 500)],
    ids=["small-tree", "large-tree", "clamped-at-the-estate-cap"],
)
async def test_a_grader_disk_holds_the_agent_tree_twice(
    tmp_path: Path, tree_bytes: int, grader_disk: int
) -> None:
    """The grader stores the agent tree and Harbor's regrade copies it again, so its
    disk is the agent's plus twice the tree, up to `boot_disk_gb_max`."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    done = await h.ship_done(spec.job_id, BatchPhase.AGENT)
    tree = await _stored_tree(h, tree_bytes)
    await h.named.write(
        done_object(spec.job_id, BatchPhase.AGENT),
        done.model_copy(update={"output_digest": tree}).model_dump_json().encode(),
    )

    await h.runner.status(handle)

    agent, grader = h.batch.requests
    assert (agent.boot_disk_gb, grader.boot_disk_gb) == (50, grader_disk)
    # Group sizing counts siblings' agents, so an advanced job still names that disk.
    assert await h.runner.handle_boot_disk(spec.job_id) == 50


def _regrade_spec(h: Harness, tree: str) -> JobSpec:
    """A regrade-only spec of the source job tree *tree*, as a Regrade submits it."""
    spec = h.spec()
    return spec.model_copy(
        update={
            "harbor_job_config": {
                "tasks": spec.harbor_job_config["tasks"],
                "verifier": {"env": {"REWARDKIT_JUDGE": "codex"}},
                "source_jobs": [
                    {
                        "action": "regrade",
                        "type": "cas",
                        "path": f"{TASK_PATH_SCHEME}{tree}:{uuid4()}",
                    }
                ],
            }
        }
    )


async def test_a_regrade_only_grader_disk_holds_its_source_tree_twice(
    tmp_path: Path,
) -> None:
    """A regrade-only job starts at its grader, which stores the source job's tree, so
    its disk adds twice that tree as an advanced grader's does."""
    h = Harness(tmp_path)

    await h.launch(_regrade_spec(h, await _stored_tree(h, 120 * GIB)))

    assert [r.boot_disk_gb for r in h.batch.requests] == [290]


async def test_a_regrade_only_group_child_counts_at_its_grader_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group's quota fit counts a regrade-only child at the disk its grader launches
    on, from its kept need before it has a handle and from its handle after."""

    async def task_toml(*_args: object) -> dict[str, bytes]:
        """A readable task.toml, so the child's need is kept rather than unread."""
        return {"task.toml": b"[verifier]\ntimeout_sec = 600.0\n"}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", task_toml
    )
    h = Harness(tmp_path)
    spec = _regrade_spec(h, await _stored_tree(h, 120 * GIB))

    need = await h.runner.launch_need(spec)
    await h.launch(spec)

    assert need is not None
    assert (need.boot_disk_gb, await h.runner.handle_boot_disk(spec.job_id)) == (
        290,
        290,
    )


async def test_a_tree_read_fault_fails_rather_than_shrinking_the_grader_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage fault other than a missing or corrupt manifest raises, as the advance's
    other reads do, instead of saving a grader on the agent's disk."""

    class Unavailable(Exception):
        """A 503 from the shared CAS."""

    h = Harness(tmp_path)
    handle = await h.launch(h.spec())
    typed = GcpBatchHandle.model_validate_json(handle.external_ref or "{}")
    typed.agent.output_digest = await _stored_tree(h, 120 * GIB)
    monkeypatch.setattr(
        h.tree_cas, "get_prefix", AsyncMock(side_effect=Unavailable("503"))
    )

    with pytest.raises(Unavailable):
        await h.runner._grader_disk(typed)


async def test_a_tree_manifest_is_decoded_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 150,000-file manifest decodes in about 0.7 s, so it runs in a worker thread
    as ingest's read of the same tree does (`batch_evidence.load_phase_tree`)."""
    from ge_core.adapters import gcp_batch_runner

    loop_thread = threading.get_ident()
    threads: list[int] = []

    def decode(raw: bytes) -> tuple[LayerEntry, ...]:
        """Record the thread the decode runs on."""
        threads.append(threading.get_ident())
        return decode_layer_manifest(raw)

    monkeypatch.setattr(gcp_batch_runner, "decode_layer_manifest", decode)
    h = Harness(tmp_path)
    handle = await h.launch(h.spec())
    typed = GcpBatchHandle.model_validate_json(handle.external_ref or "{}")
    typed.agent.output_digest = await _stored_tree(h, 120 * GIB)

    assert await h.runner._grader_disk(typed) == 290
    assert threads and loop_thread not in threads


async def test_a_regrade_only_submit_whose_tree_read_fails_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A storage fault sizing a regrade-only grader fails the submit before its
    manifest or credential secret is written, so no handleless job leaves them."""

    class Unavailable(Exception):
        """A 503 from the shared CAS."""

    h = Harness(tmp_path)
    tree = await _stored_tree(h, 120 * GIB)
    spec = _regrade_spec(h, tree)
    read = h.tree_cas.get_prefix

    async def failing(digest: str, max_bytes: int) -> bytes:
        """The source tree's manifest read fails; every other read succeeds."""
        if digest == tree:
            raise Unavailable("503")
        return await read(digest, max_bytes)

    monkeypatch.setattr(h.tree_cas, "get_prefix", failing)

    with pytest.raises(Unavailable):
        await h.launch(spec)

    assert h.secrets.payloads == {}
    with pytest.raises(FileNotFoundError):
        await h.named.read(manifest_object(spec.job_id, BatchPhase.GRADER))


async def test_a_handle_without_a_grader_disk_grades_on_the_agent_disk(
    tmp_path: Path,
) -> None:
    """A handle saved before `grader_boot_disk_gb` existed still loads, and its grader
    launches on the job's disk, as every grader did before."""
    h = Harness(tmp_path)
    handle = await h.launch(h.spec(disk_gb=80))
    saved = json.loads(handle.external_ref or "{}")
    saved.pop("grader_boot_disk_gb", None)

    older = GcpBatchHandle.model_validate(saved).model_copy(
        update={"phase": BatchPhase.GRADER}
    )

    assert h.runner._boot_disk_of(older, BatchPhase.GRADER) == 80


@pytest.mark.parametrize("kind", ["none", "missing", "corrupt"])
async def test_an_agent_tree_with_no_readable_manifest_keeps_the_job_disk(
    tmp_path: Path, kind: str
) -> None:
    """With no agent tree, or one whose manifest is missing from the CAS or corrupt,
    the grader is sized as before rather than failing its advance."""
    h = Harness(tmp_path)
    handle = await h.launch(h.spec())
    typed = GcpBatchHandle.model_validate_json(handle.external_ref or "{}")
    corrupt = (await h.tree_cas.put_bytes(b"not a layer manifest")).digest
    typed.agent.output_digest = {
        "none": None,
        "missing": "sha256:" + "0" * 64,
        "corrupt": corrupt,
    }[kind]

    assert await h.runner._grader_disk(typed) is None


@pytest.mark.parametrize("kind", ["missing", "corrupt"])
async def test_a_regrade_group_child_with_no_readable_source_tree_keeps_no_need(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A regrade child whose source manifest is missing or corrupt keeps no need, so
    the group counts it at the deciding job's disk instead of a partial one."""

    async def task_toml(*_args: object) -> dict[str, bytes]:
        """A readable task.toml, so only the source tree is left unread."""
        return {"task.toml": b"[verifier]\ntimeout_sec = 600.0\n"}

    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files", task_toml
    )
    h = Harness(tmp_path)
    corrupt = (await h.tree_cas.put_bytes(b"not a layer manifest")).digest
    tree = {"missing": "sha256:" + "0" * 64, "corrupt": corrupt}[kind]

    assert await h.runner.launch_need(_regrade_spec(h, tree)) is None


async def test_a_grader_is_placed_only_where_its_own_disk_fits(tmp_path: Path) -> None:
    """A region with room for the agent's 50 GB disk but not the grader's 290 GB takes
    the agent and never the grader, which goes where its own disk fits."""
    h = Harness(tmp_path, settings=batch_settings(placements=TWO_REGIONS))
    assert h.capacity is not None
    h.capacity.quota[("us-east1", BOOT_DISK_METRIC)] = (200.0, 0.0)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    done = await h.ship_done(spec.job_id, BatchPhase.AGENT)
    tree = await _stored_tree(h, 120 * GIB)
    await h.named.write(
        done_object(spec.job_id, BatchPhase.AGENT),
        done.model_copy(update={"output_digest": tree}).model_dump_json().encode(),
    )

    await h.runner.status(handle)

    agent, grader = h.batch.requests
    assert (agent.region, agent.boot_disk_gb) == ("us-east1", 50)
    assert (grader.region, grader.boot_disk_gb) == ("us-central1", 290)
