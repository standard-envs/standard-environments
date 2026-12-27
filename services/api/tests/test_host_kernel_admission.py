"""Publish and gcpbatch admission enforcement for `[metadata.ge] host_kernel_min`."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.routers.run_groups import _resolve_sandboxes
from ge_api.schemas import RunGroupLaunchRequest, SandboxSelection
from ge_api.services.bundles import BundleError, parse_bundle
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.run_group_lanes import lane_for
from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
from ge_api.testing import write_bundle
from ge_core.bundle import task_reference
from ge_core.config import Settings
from ge_core.ports.runner import RunStatus

SELECTION = SandboxSelection(provider="gcpbatch", project_id="p", region="r")
BASE_TOML = """[task]
name = "fixture/kernel"

[agent]
timeout_sec = 600.0

[environment]
docker_image = "ubuntu:24.04"
cpus = 2
memory_mb = 4096
"""


def _settings(*, kernel_612: bool) -> Settings:
    """Return Batch settings optionally configured with a `6.12` boot image."""
    settings = Settings()
    settings.gcpbatch.machine_type = "n2-standard-4"
    if kernel_612:
        settings.gcpbatch.kernel_boot_images = {
            "6.12": "projects/p/global/images/family/ge-batch-kernel-6-12"
        }
    return settings


class _FakeStorage:
    """Minimal storage stub matching `ObjectStorage.is_transient`."""

    def __init__(self, *, transient: bool = False) -> None:
        """Record whether storage failures should be treated as transient."""
        self._transient = transient

    def is_transient(self, _exc: BaseException) -> bool:
        """Return whether *exc* is a transient storage failure."""
        return self._transient


def _mock_admission(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, toml: str) -> None:
    """Stub external admission boundaries to serve *toml* from *tmp_path*."""
    root = tmp_path / "bundle"
    root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text(toml, encoding="utf-8")

    @asynccontextmanager
    async def materialised(_storage, _digest):
        """Yield the fake bundle root for any digest."""
        yield root

    async def mapped(_session, references):
        """Resolve every reference to a deterministic fake digest-pinned target."""
        return {ref: f"reg.example/{ref}@sha256:{'a' * 64}" for ref in references}, []

    async def live(mapping, _liveness):
        """Treat every fake mapped target as live."""
        return mapping, []

    def no_preflight(*_args, **_kwargs):
        """Report zero global preflight refusals for fake settings."""
        return []

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    monkeypatch.setattr("ge_api.services.sandbox._demote_stale", live)
    monkeypatch.setattr("ge_api.services.sandbox.preflight_reasons", no_preflight)


def _write_kernel_bundle(root: Path, host_kernel_min: str) -> Path:
    """Write a minimal valid bundle plus `[metadata.ge] host_kernel_min`."""
    write_bundle(root)
    existing = (root / "task.toml").read_text()
    (root / "task.toml").write_text(
        f"{existing}\n[metadata.ge]\nhost_kernel_min = {host_kernel_min}\n",
        encoding="utf-8",
    )
    return root


@pytest.mark.parametrize("bad", ['"6"', '"6.12.1"', '"bad"', "6.12", "true"])
def test_publish_refuses_malformed_host_kernel_min(tmp_path: Path, bad: str) -> None:
    """`parse_bundle` fails closed on invalid `[metadata.ge] host_kernel_min`."""
    root = _write_kernel_bundle(tmp_path / "bad-kernel", bad)
    with pytest.raises(BundleError, match="host_kernel_min"):
        parse_bundle(root)


def test_publish_validates_host_kernel_min_before_compose(tmp_path: Path) -> None:
    """Malformed `host_kernel_min` fails with `BundleError` even with bad Compose."""
    root = _write_kernel_bundle(tmp_path / "bad-kernel-and-compose", '"bad"')
    compose_dir = root / "environment"
    compose_dir.mkdir(exist_ok=True)
    (compose_dir / "docker-compose.yaml").write_text(
        "services:\n  agent:\n    privileged: true\n",
        encoding="utf-8",
    )
    with pytest.raises(BundleError, match="host_kernel_min"):
        parse_bundle(root)


def test_publish_accepts_valid_host_kernel_min(tmp_path: Path) -> None:
    """`parse_bundle` accepts a valid `"6.12"` kernel floor."""
    root = _write_kernel_bundle(tmp_path / "good-kernel", '"6.12"')
    assert parse_bundle(root).qualified_name == "acme/widget"


@pytest.mark.parametrize(
    ("toml", "kernel_612", "expect_refused"),
    [
        (f'{BASE_TOML}\n[metadata.ge]\nhost_kernel_min = "6.12"\n', False, True),
        (f'{BASE_TOML}\n[metadata.ge]\nhost_kernel_min = "bad"\n', True, True),
        (f'{BASE_TOML}\n[metadata.ge]\nhost_kernel_min = "6.12"\n', True, False),
        (BASE_TOML, False, False),
    ],
)
async def test_single_and_group_admission_enforce_host_kernel_min(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toml: str,
    kernel_612: bool,
    expect_refused: bool,
) -> None:
    """`resolve_sandbox` & `resolve_run_group_sandboxes` refuse unmet/invalid kernel."""
    _mock_admission(monkeypatch, tmp_path, toml)
    settings = _settings(kernel_612=kernel_612)
    single_task = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="org")
    indexed_group_task = SimpleNamespace(
        task_id=None,
        org="org",
        archive_digest="sha256:a",
        runtime_verifier_environment_mode="shared",
        runtime_has_explicit_steps=False,
        runtime_image_references=[],
    )

    if expect_refused:
        with pytest.raises(JobSubmissionRefused, match="host_kernel_min"):
            await resolve_sandbox(
                SELECTION,
                settings=settings,
                storage=_FakeStorage(),
                task=single_task,
                session=AsyncMock(),
            )
        with pytest.raises(JobSubmissionRefused, match="host_kernel_min"):
            await resolve_run_group_sandboxes(
                SELECTION,
                settings=settings,
                tasks=[indexed_group_task],
                session=AsyncMock(),
                storage=_FakeStorage(),  # type: ignore[arg-type]
            )
    else:
        env, single_kwargs = await resolve_sandbox(
            SELECTION,
            settings=settings,
            storage=_FakeStorage(),
            task=single_task,
            session=AsyncMock(),
        )
        assert env == "gcpbatch"
        resolved = await resolve_run_group_sandboxes(
            SELECTION,
            settings=settings,
            tasks=[indexed_group_task],
            session=AsyncMock(),
            storage=_FakeStorage(),  # type: ignore[arg-type]
        )
        assert len(resolved) == 1
        expected = "6.12" if "host_kernel_min" in toml else None
        assert single_kwargs.get("host_kernel_min") == expected
        item = resolved[0]
        group_kwargs = item[1] if isinstance(item, tuple) else item.environment_kwargs
        assert group_kwargs.get("host_kernel_min") == expected


async def test_omitted_sandbox_checks_only_kernel_min(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Omitted sandbox checks `host_kernel_min`; keyless/unreadable keep main path."""
    from ge_core.bundle import CorruptBundleObject, LegacyTarballBundle
    from ge_core.config import RunnerEnvironment
    from ge_core.storage_stream import TooLarge

    storage = _FakeStorage()
    _mock_admission(
        monkeypatch, tmp_path, BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.12"\n'
    )
    single_task = SimpleNamespace(task_id=None, archive_digest="sha256:a", org="org")
    unmet = _settings(kernel_612=False)
    unmet.runner.environment = RunnerEnvironment.GCPBATCH
    with pytest.raises(JobSubmissionRefused, match="host_kernel_min"):
        await resolve_sandbox(
            None,
            settings=unmet,
            storage=storage,
            task=single_task,
            session=AsyncMock(),
        )

    met = _settings(kernel_612=True)
    met.runner.environment = RunnerEnvironment.GCPBATCH
    env, omitted_kwargs = await resolve_sandbox(
        None,
        settings=met,
        storage=storage,
        task=single_task,
        session=AsyncMock(),
    )
    assert env == "gcpbatch"
    assert omitted_kwargs == {"host_kernel_min": "6.12"}

    # Keyless or malformed-unrelated task on omitted sandbox returns ("gcpbatch", {}).
    _mock_admission(
        monkeypatch,
        tmp_path / "keyless",
        BASE_TOML + '\n[environment]\ngpu_types = ["not-a-gpu"]\n',
    )
    assert await resolve_sandbox(
        None,
        settings=unmet,
        storage=storage,
        task=single_task,
        session=AsyncMock(),
    ) == ("gcpbatch", {})

    # Unreadable storage, legacy tarball, or oversize bundle keeps main's (env, {}).
    for exc, transient in (
        (OSError("temporary store timeout"), True),
        (CorruptBundleObject("bad object", "sha256:a"), False),
        (LegacyTarballBundle("legacy tarball archive"), False),
        (TooLarge("over 100 MiB"), False),
    ):

        @asynccontextmanager
        async def failing_view(_storage, _digest, _exc=exc):
            """Raise the simulated bundle read failure on omitted-sandbox lookup."""
            raise _exc
            yield tmp_path

        monkeypatch.setattr("ge_api.services.sandbox.admission_view", failing_view)
        assert await resolve_sandbox(
            None,
            settings=met,
            storage=_FakeStorage(transient=transient),
            task=single_task,
            session=AsyncMock(),
        ) == ("gcpbatch", {})


async def test_mixed_kernel_floor_run_group_launches_each_child_on_its_own_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Mixed floors (`6.8`, `6.12`, keyless) admit and boot per-child images."""
    import ge_core.runner_contract as runner_contract

    def recipe() -> str:
        """Skip the checkout recipe; this case asserts boot images."""
        return "r" * 16

    monkeypatch.setattr(runner_contract, "recipe_ingredient", recipe)
    from ge_core.gcp_batch.testing import Harness, batch_settings

    img_6_9 = "projects/p/global/images/family/ge-batch-kernel-6-9"
    img_6_12 = "projects/p/global/images/family/ge-batch-kernel-6-12"
    img_6_18 = "projects/p/global/images/family/ge-batch-kernel-6-18"
    batch_cfg = batch_settings(
        kernel_boot_images={"6.9": img_6_9, "6.12": img_6_12, "6.18": img_6_18}
    )
    harness = Harness(tmp_path / "batch", settings=batch_cfg)

    async def runner_image(*_args: object, **_kwargs: object) -> str:
        """Skip the checkout contract; this case asserts boot images."""
        return "runner@sha256:" + ("a" * 64)

    monkeypatch.setattr(harness.runner, "_runner_image", runner_image)

    async def stage(name: str, toml: str) -> str:
        """Store a real task bundle in *harness* CAS and return its digest."""
        task_dir = tmp_path / "bundles" / name
        task_dir.mkdir(parents=True)
        (task_dir / "task.toml").write_text(toml, encoding="utf-8")
        (task_dir / "instruction.md").write_text("hi\n", encoding="utf-8")
        return (await harness.tree_cas.put_dir_layered(task_dir)).digest

    digest_68 = await stage(
        "task-68",
        BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.8"\n',
    )
    digest_612 = await stage(
        "task-612",
        BASE_TOML + '\n[metadata.ge]\nhost_kernel_min = "6.12"\n',
    )
    digest_plain = await stage("task-plain", BASE_TOML)

    def subject(digest: str) -> SimpleNamespace:
        """Build a `StoredRunSubject`-shaped row pointing at *digest* in CAS."""
        return SimpleNamespace(
            task_id=None,
            org="org",
            archive_digest=digest,
            runtime_verifier_environment_mode="separate",
            runtime_has_explicit_steps=False,
            runtime_image_references=[],
        )

    def no_preflight(*_args, **_kwargs):
        """Bypass external GCP preflight probes while keeping CAS admission real."""
        return []

    async def empty_map(_session, _references):
        """Return empty image map when child tasks have no external image refs."""
        return {}, []

    monkeypatch.setattr("ge_api.services.sandbox.preflight_reasons", no_preflight)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", empty_map)

    assert "host_kernel_min" in lane_for("gcpbatch").per_task_kwargs
    api_settings = Settings(gcpbatch=batch_cfg)
    selection = SandboxSelection(
        provider="gcpbatch", project_id=batch_cfg.project, region=batch_cfg.region
    )
    plans = await _resolve_sandboxes(
        session=AsyncMock(),
        principal=SimpleNamespace(is_admin=False),
        services=SimpleNamespace(settings=api_settings, storage=harness.tree_cas),
        image_publisher=None,
        image_liveness=None,
        run=RunGroupLaunchRequest(agents=["claude-code"], sandbox=selection),
        prepared=SimpleNamespace(
            tasks=[
                SimpleNamespace(ran=subject(digest_68)),
                SimpleNamespace(ran=subject(digest_612)),
                SimpleNamespace(ran=subject(digest_plain)),
            ]
        ),
    )
    assert plans == [
        (
            "gcpbatch",
            {
                "project_id": batch_cfg.project,
                "region": batch_cfg.region,
                "host_kernel_min": "6.8",
            },
        ),
        (
            "gcpbatch",
            {
                "project_id": batch_cfg.project,
                "region": batch_cfg.region,
                "host_kernel_min": "6.12",
            },
        ),
        ("gcpbatch", {"project_id": batch_cfg.project, "region": batch_cfg.region}),
    ]

    for digest, (env, plan_kwargs) in zip(
        (digest_68, digest_612, digest_plain), plans, strict=True
    ):
        spec = harness.spec(dataset="frontiercs-2")
        spec.harbor_job_config["tasks"] = [{"path": task_reference(digest)}]
        spec.environment = env
        spec.environment_kwargs = dict(plan_kwargs)
        handle = await harness.launch(spec)
        assert handle.status is RunStatus.RUNNING

    assert len(harness.batch.requests) == 3
    assert harness.batch.requests[0].boot_image == img_6_9
    assert harness.batch.requests[1].boot_image == img_6_12
    assert harness.batch.requests[2].boot_image == batch_cfg.boot_image
