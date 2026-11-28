"""Publish and gcpbatch admission enforcement for `[metadata.ge] host_kernel_min`."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ge_api.schemas import SandboxSelection
from ge_api.services.bundles import BundleError, parse_bundle
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
from ge_api.testing import write_bundle
from ge_core.config import Settings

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


def _mock_admission(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, toml: str) -> None:
    root = tmp_path / "bundle"
    root.mkdir(parents=True, exist_ok=True)
    (root / "task.toml").write_text(toml, encoding="utf-8")

    @asynccontextmanager
    async def materialised(_storage, _digest):
        yield root

    async def mapped(_session, references):
        return {ref: f"reg.example/{ref}@sha256:{'a' * 64}" for ref in references}, []

    async def live(mapping, _liveness):
        return mapping, []

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", materialised)
    monkeypatch.setattr("ge_api.services.sandbox.registry_image_map", mapped)
    monkeypatch.setattr("ge_api.services.sandbox._demote_stale", live)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )


def _write_kernel_bundle(root: Path, host_kernel_min: str) -> Path:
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


def test_publish_accepts_valid_host_kernel_min(tmp_path: Path) -> None:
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
                storage=object(),
                task=single_task,
                session=AsyncMock(),
            )
        with pytest.raises(JobSubmissionRefused, match="host_kernel_min"):
            await resolve_run_group_sandboxes(
                SELECTION,
                settings=settings,
                tasks=[indexed_group_task],
                session=AsyncMock(),
                storage=object(),  # type: ignore[arg-type]
            )
    else:
        env, single_kwargs = await resolve_sandbox(
            SELECTION,
            settings=settings,
            storage=object(),
            task=single_task,
            session=AsyncMock(),
        )
        assert env == "gcpbatch"
        resolved = await resolve_run_group_sandboxes(
            SELECTION,
            settings=settings,
            tasks=[indexed_group_task],
            session=AsyncMock(),
            storage=object(),  # type: ignore[arg-type]
        )
        assert len(resolved) == 1
        expected = "6.12" if "host_kernel_min" in toml else None
        assert single_kwargs.get("host_kernel_min") == expected
        item = resolved[0]
        group_kwargs = item[1] if isinstance(item, tuple) else item.environment_kwargs
        assert group_kwargs.get("host_kernel_min") == expected


async def test_omitted_sandbox_enforces_kernel_min_and_group_allows_mixed_floors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Omitted sandbox enforces `host_kernel_min` and mixed run groups agree."""
    from ge_api.services.run_group_lanes import lane_for
    from ge_core.config import RunnerEnvironment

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
            storage=object(),
            task=single_task,
            session=AsyncMock(),
        )

    met = _settings(kernel_612=True)
    met.runner.environment = RunnerEnvironment.GCPBATCH
    env, omitted_kwargs = await resolve_sandbox(
        None,
        settings=met,
        storage=object(),
        task=single_task,
        session=AsyncMock(),
    )
    assert env == "gcpbatch"
    assert omitted_kwargs == {"host_kernel_min": "6.12"}
    assert "host_kernel_min" in lane_for("gcpbatch").per_task_kwargs

    # Keyless or malformed-unrelated task on omitted sandbox returns ("gcpbatch", {}).
    _mock_admission(
        monkeypatch,
        tmp_path / "keyless",
        BASE_TOML + '\n[environment]\ngpu_types = ["not-a-gpu"]\n',
    )
    assert await resolve_sandbox(
        None,
        settings=unmet,
        storage=object(),
        task=single_task,
        session=AsyncMock(),
    ) == ("gcpbatch", {})

    # Mixed-floor run group passes the router's uniform-plan check via per_task_kwargs.
    from ge_api.routers.run_groups import _resolve_sandboxes

    async def fake_group_sandboxes(*_args, **_kwargs):
        return [("gcpbatch", {"host_kernel_min": "6.12"}), ("gcpbatch", {})]

    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", fake_group_sandboxes
    )
    plans = await _resolve_sandboxes(
        session=AsyncMock(),
        principal=SimpleNamespace(is_admin=False),
        services=SimpleNamespace(settings=met, storage=object()),
        image_publisher=None,
        image_liveness=None,
        run=SimpleNamespace(sandbox=SELECTION, gateway=None),
        prepared=SimpleNamespace(
            tasks=[
                SimpleNamespace(ran=single_task),
                SimpleNamespace(ran=SimpleNamespace(task_id=None)),
            ]
        ),
    )
    assert plans == [("gcpbatch", {"host_kernel_min": "6.12"}), ("gcpbatch", {})]
