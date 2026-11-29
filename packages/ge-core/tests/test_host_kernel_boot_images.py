"""Task-declared `[metadata.ge] host_kernel_min` boot-image selection & refusal."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_core.adapters.gcp_batch_runner import GcpBatchRefused
from ge_core.bundle import task_reference
from ge_core.config import GcpBatchSettings
from ge_core.gcp_batch.client import SUCCEEDED
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.shape import (
    InvalidHostKernelMin,
    declared_task,
    parse_kernel_version,
)
from ge_core.gcp_batch.testing import Harness, batch_settings
from ge_core.ports.runner import RunStatus

BASE_TOML = """[agent]
timeout_sec = 600.0
[environment]
cpus = 2
memory_mb = 4096
"""

KERNEL_6_12_IMAGE = "projects/proj/global/images/family/ge-batch-kernel-6-12"


def test_parse_kernel_version_and_declared_task() -> None:
    """Valid `host_kernel_min` parses to normalized string; malformed raises."""
    task = declared_task(BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.12"\n')
    assert task.host_kernel_min == "6.12"
    assert declared_task(BASE_TOML).host_kernel_min is None
    assert parse_kernel_version("6.12") == (6, 12)
    assert parse_kernel_version("6.9") < parse_kernel_version("6.12")


@pytest.mark.parametrize(
    "bad_value",
    [
        '"6"',
        '"6.12.1"',
        '"6.12+bpo"',
        '""',
        '"0.0"',
        '"linux-6.12"',
        f'"{"5" * 5000}.0"',
        "6.12",
        "true",
    ],
)
def test_invalid_host_kernel_min_raises(bad_value: str) -> None:
    """Malformed `[metadata.ge] host_kernel_min` is rejected rather than ignored."""
    with pytest.raises(InvalidHostKernelMin):
        declared_task(f"{BASE_TOML}\n[metadata.ge]\nhost_kernel_min = {bad_value}\n")


def test_kernel_boot_images_rejects_duplicate_normalized_keys() -> None:
    """Equivalent version keys such as `'06.12'` and `'6.12'` fail settings load."""
    with pytest.raises(ValueError, match="duplicate"):
        GcpBatchSettings(
            kernel_boot_images={
                "06.12": "projects/p/global/images/family/a",
                "6.12": "projects/p/global/images/family/b",
            }
        )


@pytest.mark.parametrize("blank", ["", "   "])
def test_kernel_boot_images_rejects_empty_values(blank: str) -> None:
    """Empty or whitespace-only boot images in `kernel_boot_images` fail load."""
    with pytest.raises(ValueError, match="empty"):
        GcpBatchSettings(kernel_boot_images={"6.12": blank})


def test_kernel_boot_images_uses_numeric_version_ordering() -> None:
    """Int-tuple comparison picks `"6.12"`, never `"6.9"` (unlike string order)."""
    settings = GcpBatchSettings(
        boot_image="projects/batch-custom-image/global/images/family/batch-debian-12-official",
        dataset_boot_images={"apex-agents": "projects/p/global/images/family/apex"},
        kernel_boot_images={
            "6.9": "projects/p/global/images/family/ge-batch-kernel-6-9",
            "6.12": KERNEL_6_12_IMAGE,
            "6.18": "projects/p/global/images/family/ge-batch-kernel-6-18",
        },
    )
    assert (
        settings.boot_image_for("frontiercs-2", host_kernel_min="6.12")
        == KERNEL_6_12_IMAGE
    )
    assert (
        settings.boot_image_for("apex-agents", host_kernel_min="6.12")
        == KERNEL_6_12_IMAGE
    )
    assert (
        settings.boot_image_for("apex-agents", host_kernel_min="6.13")
        == "projects/p/global/images/family/ge-batch-kernel-6-18"
    )
    assert (
        settings.boot_image_for("apex-agents") == "projects/p/global/images/family/apex"
    )
    assert settings.boot_image_for("unbaked") == settings.boot_image
    assert settings.host_kernel_reason("6.19") is not None


async def _stage_task(h: Harness, task_toml: str, name: str, *, dataset: str) -> object:
    """Store a minimal task bundle carrying *task_toml* in the harness's CAS."""
    task_dir = h.tree_cas._root.parent / name
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.toml").write_text(task_toml, encoding="utf-8")
    (task_dir / "instruction.md").write_text("hi\n", encoding="utf-8")
    digest = (await h.tree_cas.put_dir_layered(task_dir)).digest
    spec = h.spec(dataset=dataset)
    spec.harbor_job_config["tasks"] = [{"path": task_reference(digest)}]
    return spec


async def test_runner_selects_kernel_boot_image_or_refuses_when_missing(
    tmp_path: Path,
) -> None:
    """Runner selects `ge-batch-kernel-6-12` when satisfied and refuses otherwise."""
    configured = batch_settings(kernel_boot_images={"6.12": KERNEL_6_12_IMAGE})
    h = Harness(tmp_path, settings=configured)
    spec = await _stage_task(
        h,
        BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.12"\n',
        "task-need612",
        dataset="dev-admin",
    )
    handle = await h.launch(spec)
    assert h.batch.requests[0].boot_image == KERNEL_6_12_IMAGE
    assert handle.external_ref is not None
    assert (
        GcpBatchHandle.model_validate_json(handle.external_ref).boot_image
        == KERNEL_6_12_IMAGE
    )

    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)
    assert h.batch.requests[1].boot_image == KERNEL_6_12_IMAGE

    # Without a >= 6.12 boot image configured, launch fails closed with GcpBatchRefused.
    h_missing = Harness(
        tmp_path / "missing",
        settings=batch_settings(kernel_boot_images={"6.1": "img61"}),
    )
    missing_spec = await _stage_task(
        h_missing,
        BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.12"\n',
        "task-missing",
        dataset="frontiercs-2",
    )
    with pytest.raises(GcpBatchRefused, match="host_kernel_min"):
        await h_missing.launch(missing_spec)

    # Malformed host_kernel_min in CAS fails closed instead of falling back.
    bad_spec = await _stage_task(
        h,
        BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "bad"\n',
        "task-bad-kernel",
        dataset="frontiercs-2",
    )
    with pytest.raises(GcpBatchRefused, match="host_kernel_min"):
        await h.launch(bad_spec)

    # A task declaring no kernel requirement keeps the default image unchanged.
    plain_spec = await _stage_task(h, BASE_TOML, "task-plain", dataset="unbaked")
    plain_handle = await h.launch(plain_spec)
    assert plain_handle.status is RunStatus.RUNNING
    assert h.batch.requests[2].boot_image == configured.boot_image

    # Even if CAS cannot re-read task.toml at launch, admitted host_kernel_min holds.
    unread_handle = await h.launch(
        h.spec(dataset="frontiercs-2", host_kernel_min="6.12")
    )
    assert unread_handle.status is RunStatus.RUNNING
    assert h.batch.requests[3].boot_image == KERNEL_6_12_IMAGE
    with pytest.raises(GcpBatchRefused, match="host_kernel_min"):
        await h_missing.launch(
            h_missing.spec(dataset="frontiercs-2", host_kernel_min="6.12")
        )

    # Higher floor wins regardless of whether derived or admitted comes first.
    kernel_6_20_image = "projects/proj/global/images/family/ge-batch-kernel-6-20"
    h_two = Harness(
        tmp_path / "two",
        settings=batch_settings(
            kernel_boot_images={"6.12": KERNEL_6_12_IMAGE, "6.20": kernel_6_20_image}
        ),
    )
    two_spec = await _stage_task(
        h_two,
        BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.12"\n',
        "task-612-and-620",
        dataset="frontiercs-2",
    )
    two_spec.environment_kwargs["host_kernel_min"] = "6.20"
    await h_two.launch(two_spec)
    assert h_two.batch.requests[0].boot_image == kernel_6_20_image

    rev_spec = await _stage_task(
        h_two,
        BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.20"\n',
        "task-620-and-612",
        dataset="frontiercs-2",
    )
    rev_spec.environment_kwargs["host_kernel_min"] = "6.12"
    await h_two.launch(rev_spec)
    assert h_two.batch.requests[1].boot_image == kernel_6_20_image
