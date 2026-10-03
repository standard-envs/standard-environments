"""PR 632 regressions for builder trust, queue isolation and deployment paths."""

import importlib.util
import os
from pathlib import Path

import pytest

from ge_core.config import Settings, TemporalSettings


@pytest.mark.parametrize(
    "queue",
    [
        "run_task_queue",
        "control_task_queue",
        "local_task_queue",
        "dataset_task_queue",
    ],
)
def test_signing_queue_refuses_every_explicit_activity_collision(queue):
    """Incompatible activity pollers must never share the signing queue."""
    with pytest.raises(ValueError, match="runner_image_task_queue"):
        TemporalSettings(**{queue: "same", "runner_image_task_queue": "same"})


@pytest.mark.parametrize("queue", ["run_task_queue", "control_task_queue"])
def test_deployment_suffix_cannot_create_a_signing_queue_collision(queue):
    """Deployment scoping validates its effective names before serving work."""
    settings = TemporalSettings(
        runner_image_task_queue=f"{getattr(TemporalSettings(), queue)}.prod"
    )
    with pytest.raises(ValueError, match="runner_image_task_queue"):
        settings.for_deployment("prod")


def test_builder_default_follows_the_configured_data_directory(tmp_path):
    """Moving durable state also moves runner build snapshots."""
    settings = Settings(_env_file=None, data_dir=tmp_path / "durable")
    assert settings.runner_build_work_dir == tmp_path / "durable" / "runner-builds"
    explicit = tmp_path / "builder"
    settings.runner_publication.build_work_dir = explicit
    assert settings.runner_build_work_dir == explicit


def test_vm_lane_rows_define_image_providers_and_entrypoints():
    """Shared VM images require bootstrap modules; host-driven VMs retain capacity."""
    from ge_core.lanes import LANES, RUNNER_IMAGE_LANES, VM_LANES, QueueScope
    from ge_core.runner_images import RUNNER_MODULES, expected_entrypoint

    for spec in LANES.values():
        assert bool(spec.runner_module) == (
            spec.uses_vm and spec.queue_scope is QueueScope.SHARED
        )
        if spec.runner_module:
            assert RUNNER_MODULES[spec.environment.value] == spec.runner_module
            assert expected_entrypoint(spec.environment.value)[-1] == spec.runner_module
    assert "ec2" in VM_LANES
    assert "ec2" not in RUNNER_IMAGE_LANES
    assert "ec2" not in RUNNER_MODULES


@pytest.mark.parametrize("key", ["private", "public"])
@pytest.mark.parametrize("failure", ["write", "close"])
def test_key_generation_failure_removes_owned_files_and_allows_retry(
    tmp_path, monkeypatch, key, failure
):
    """Failed writes and closes leave no partial authority blocking setup."""
    script = (
        Path(__file__).resolve().parents[3] / "infra/beast/runner_publication_keys.py"
    )
    spec = importlib.util.spec_from_file_location("runner_keys_failure", script)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    original = os.fdopen
    calls = 0

    class BrokenFile:
        """Inject a write or close error after the target file exists."""

        def __init__(self, file):
            """Retain the actual file so descriptor cleanup remains real."""
            self.file = file

        def __enter__(self):
            """Expose the failing writer."""
            return self

        def write(self, data):
            """Leave a partial file before simulating a full filesystem."""
            self.file.write(data[:8])
            if failure == "write":
                raise OSError("disk full")

        def __exit__(self, *args):
            """Close the actual descriptor and optionally fail its flush."""
            self.file.close()
            if failure == "close":
                raise OSError("close failed")

    def broken_open(descriptor, mode):
        """Fail the requested key file, preserving normal handling for the other."""
        nonlocal calls
        calls += 1
        file = original(descriptor, mode)
        return BrokenFile(file) if calls == (1 if key == "private" else 2) else file

    monkeypatch.setattr(os, "fdopen", broken_open)
    with pytest.raises(OSError):
        helper.generate(tmp_path)
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(os, "fdopen", original)
    assert all(path.exists() for path in helper.generate(tmp_path)[:2])


def test_key_generation_preserves_a_public_file_created_by_another_writer(
    tmp_path, monkeypatch
):
    """An exclusive-create race must never delete another invocation's public key."""
    script = (
        Path(__file__).resolve().parents[3] / "infra/beast/runner_publication_keys.py"
    )
    spec = importlib.util.spec_from_file_location("runner_keys_race", script)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    original = os.open
    public = tmp_path / "runner-publication-public.pem"

    def racing_open(path, flags, mode):
        """Create a competing public file just before exclusive creation."""
        if Path(path) == public:
            public.write_bytes(b"another authority")
        return original(path, flags, mode)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(FileExistsError):
        helper.generate(tmp_path)
    assert public.read_bytes() == b"another authority"
    assert not (tmp_path / "runner-publication-private.pem").exists()
