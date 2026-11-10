import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_image_sources import source_task
from test_task_image_build import network_command_result

from ge_core.harbor import image_build
from ge_core.harbor.attempt_outcome import (
    classify_agent_record,
    classify_verifier_phase,
)
from ge_core.harbor.image_build import (
    TaskImageBuilder,
    TaskImageBuildError,
    TaskImageBuildSetupError,
    cleanup_image_builds,
    make_task_image_builder,
)
from ge_core.harbor.image_sources import inspect_image_sources


@pytest.fixture(autouse=True)
def amd64_daemon(monkeypatch):
    """These Docker command fixtures describe an AMD64 daemon."""
    monkeypatch.setattr(
        "ge_core.harbor.image_build.host_platform", lambda: "linux/amd64"
    )


async def test_a_builder_made_for_a_cancelled_caller_leaves_no_journal(
    tmp_path, monkeypatch
):
    """A caller cancelled while its builder is made in a thread (review, PR 1721) left
    that builder's journal in a state root no cleanup scan reaches."""
    approving, release, discarded = (threading.Event() for _ in range(3))
    approve, discard = image_build.approved_source_images, TaskImageBuilder.discard

    def slow_approval(*args, **kwargs):
        """Hold the constructor in source approval until the caller is cancelled."""
        approving.set()
        release.wait(5)
        return approve(*args, **kwargs)

    def observed_discard(builder):
        """Discard as usual and say so to the waiting test."""
        discard(builder)
        discarded.set()

    monkeypatch.setattr(image_build, "approved_source_images", slow_approval)
    monkeypatch.setattr(TaskImageBuilder, "discard", observed_discard)
    state = tmp_path / "state"
    making = asyncio.create_task(
        make_task_image_builder(
            TaskImageBuilder,
            inspect_image_sources(source_task(tmp_path / "task")),
            "environment",
            tmp_path / "log",
            state=state,
        )
    )
    assert await asyncio.to_thread(approving.wait, 5)
    making.cancel()
    with pytest.raises(asyncio.CancelledError):
        await making
    release.set()
    assert await asyncio.to_thread(discarded.wait, 5)
    assert list(state.glob("ge-task-build-*")) == []


@pytest.mark.parametrize("role", ["environment", "tests"])
async def test_network_initialization_is_retryable_setup(tmp_path, monkeypatch, role):
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")), role, tmp_path / "log"
    )

    async def unavailable(command):
        raise RuntimeError("trusted egress sidecar unavailable")

    monkeypatch.setattr(builder.network, "start", unavailable)
    with pytest.raises(TaskImageBuildSetupError) as error:
        await builder.build(10)
    record = {
        "exception_info": {
            "exception_type": type(error.value).__name__,
            "exception_message": str(error.value),
        }
    }
    failure = (
        classify_agent_record(record)
        if role == "environment"
        else classify_verifier_phase(record, None)
    )
    assert failure.retryable is True
    assert json.loads(builder.journal.read_text())["network_created"] is True


@pytest.mark.parametrize("fault", ["client", "channel", "gcp", "client_timeout"])
async def test_later_recipe_client_setup_failure_is_retryable(
    tmp_path, monkeypatch, fault
):
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")), "tests", tmp_path / "log"
    )
    calls = {"client": 0, "channel": 0, "gcp": 0}
    builds = []

    async def client(*args):
        calls["client"] += 1
        if calls["client"] == 4:
            if fault == "client":
                raise RuntimeError("Docker client transport unavailable")
            if fault == "client_timeout":
                await asyncio.Event().wait()
        return {}

    def channel(*args):
        calls["channel"] += 1
        if fault == "channel" and calls["channel"] == 2:
            raise RuntimeError("registry token channel unavailable")

    async def gcp(*args):
        calls["gcp"] += 1
        if fault == "gcp" and calls["gcp"] == 2:
            raise RuntimeError("registry token refresh unavailable")

    async def subprocess(*args, **kwargs):
        if args[1:3] == ("buildx", "build"):
            builds.append(args)
            assert "EXPERIMENTAL_BUILDKIT_SOURCE_POLICY" in kwargs["env"]
            for arg in args:
                if arg.startswith("type=oci,dest="):
                    layout = Path(arg.split("dest=", 1)[1].split(",", 1)[0])
                    layout.mkdir(parents=True)
                    (layout / "index.json").write_text(
                        json.dumps({"manifests": [{"digest": "sha256:" + "a" * 64}]})
                    )
        output = asyncio.StreamReader()
        output.feed_data(network_command_result(args[1:]).encode())
        output.feed_eof()

        async def wait():
            return 0

        return SimpleNamespace(stdout=output, wait=wait, returncode=0)

    monkeypatch.setattr("ge_core.harbor.image_build.build_client_environment", client)
    monkeypatch.setattr(
        "ge_core.harbor.image_build.refresh_channel_registry_auth", channel
    )
    monkeypatch.setattr("ge_core.harbor.image_build.refresh_gcp_registry_auth", gcp)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", subprocess)
    with pytest.raises(TaskImageBuildSetupError) as error:
        await builder.build(0.5 if fault == "client_timeout" else 10)
    assert len(builds) == 1
    failure = classify_verifier_phase(
        {
            "exception_info": {
                "exception_type": type(error.value).__name__,
                "exception_message": str(error.value),
            }
        },
        None,
    )
    assert failure.phase == "verifier"
    assert failure.retryable is True
    assert failure.code == "task_image_build_setup_failed"


@pytest.mark.parametrize(
    "fault", ["proxy", "image", "builder_client", "network_inventory"]
)
async def test_network_cleanup_progress_survives_later_failure(
    tmp_path, monkeypatch, fault
):
    state = tmp_path / "state"
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "log",
        state,
    )
    builder.created = builder.network_created = True
    builder.images = {"main": builder.name + ":main"}
    builder.save()
    builders = {builder.name}
    containers = {builder.network.owner, builder.network.proxy}
    networks = {builder.network.network}
    images = set(builder.images.values())
    failed = False

    async def command(self, *args, **kwargs):
        nonlocal failed
        if args[:2] in (("buildx", "rm"), ("buildx", "ls")):
            if fault == "builder_client" and not failed:
                if args[1] == "ls":
                    failed = True
                raise TaskImageBuildSetupError("Docker client transport unavailable")
            if args[1] == "rm":
                builders.remove(args[-1])
        elif args[0] == "ps":
            return (
                "present"
                if any(f"name=^/{name}$" == args[-1] for name in containers)
                else ""
            )
        elif args[:2] == ("rm", "--force"):
            if fault == "proxy" and args[-1] == builder.network.proxy and not failed:
                failed = True
                raise RuntimeError("proxy cleanup temporarily unavailable")
            containers.remove(args[-1])
        elif args[:2] == ("network", "ls"):
            if fault == "network_inventory" and not failed:
                failed = True
                raise RuntimeError("network inventory unavailable")
            return "present" if networks else ""
        elif args[:2] == ("network", "rm"):
            if containers:
                raise RuntimeError("network still has active endpoints")
            networks.remove(args[-1])
        elif args[:2] == ("image", "ls"):
            return "present" if args[-1] in images else ""
        elif args[:2] == ("image", "rm"):
            if fault == "image" and not failed:
                failed = True
                raise RuntimeError("image cleanup temporarily unavailable")
            images.remove(args[-1])
        return ""

    monkeypatch.setattr(TaskImageBuilder, "command", command)
    with pytest.raises(TaskImageBuildError):
        await builder.close()
    journal = json.loads(builder.journal.read_text())
    assert journal["created"] is (fault == "builder_client")
    assert journal["network_created"] is (fault in ("proxy", "network_inventory"))
    assert bool(journal["images"]) is (fault == "image")
    await cleanup_image_builds(state)
    assert not (builders or containers or networks or images)
    assert not builder.root.exists()
    await cleanup_image_builds(state)
