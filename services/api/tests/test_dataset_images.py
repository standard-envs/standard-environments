"""Dataset image publishing (ticket 312): every path a local-only image can take."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from ge_api.services import dataset_images as di
from ge_api.services.dataset_images import (
    DatasetImagePublisher,
    HeartbeatingShell,
    ImagePublishError,
    ShellResult,
    SshShell,
    batch_registry,
    build_flag_for,
    registry_ref_for,
)
from ge_api.services.sandbox import _unmapped_reasons
from ge_api.settings import ApiSettings
from ge_core.config import Settings, TemporalSettings

REGISTRY = "us-east1-docker.pkg.dev/p/ge"
DIGEST = "sha256:" + "d" * 64
OK = ShellResult(0, "", "")
MISSING = ShellResult(1, "", "ERROR: manifest unknown: not found")


class FakeShell:
    """Answers each command by the first matching rule, and records the order."""

    def __init__(self, *rules: tuple[str, ShellResult | Exception]) -> None:
        self.rules = list(rules)
        self.commands: list[str] = []

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        self.commands.append(command)
        for needle, answer in self.rules:
            if needle in command:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected command: {command}")

    def ran(self, needle: str) -> bool:
        return any(needle in c for c in self.commands)


def publisher(build: FakeShell, registry: FakeShell) -> DatasetImagePublisher:
    return DatasetImagePublisher(
        registry=REGISTRY,
        catalog_root=PurePosixPath("/catalog"),
        build_shell=build,
        registry_shell=registry,
    )


def test_registry_ref_and_build_flag_follow_the_naming_convention() -> None:
    assert (
        registry_ref_for(REGISTRY, "ace-food-env:0.1.0")
        == f"{REGISTRY}/ace-food-env:0.1.0"
    )
    assert (
        registry_ref_for(REGISTRY, "ghcr.io/x/y-grader:2") == f"{REGISTRY}/x/y-grader:2"
    )
    assert build_flag_for("ace-food-env:0.1.0") == "--agent"
    assert build_flag_for("ace-food-grader:0.1.0") == "--grader"
    assert build_flag_for("prbench-world:1") == ""


@pytest.fixture
def cleaned_registry(monkeypatch: pytest.MonkeyPatch):
    """REGISTRY is this estate's `ge` repository (registry host + project), the one
    the cleanup policy covers."""
    from ge_core.config import get_settings

    monkeypatch.setenv("GE_GCPBATCH__REGISTRY_HOST", REGISTRY.split("/")[0])
    monkeypatch.setenv("GE_GCPBATCH__PROJECT", REGISTRY.split("/")[1])
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("reference", ["batch-runner-env:1", "batch-runner/x:2"])
def test_a_task_image_named_like_a_cleaned_runner_package_is_refused(
    reference: str, cleaned_registry
) -> None:
    """Codex PR 616: the cleanup policy matches package-name prefixes, so a task image
    under `batch-runner*` would be deleted by age; its publish is refused instead."""
    with pytest.raises(di.ImagePublishError) as refused:
        registry_ref_for(REGISTRY, reference)
    assert refused.value.code == "registry_path_reserved"


def test_batch_registry_derives_from_the_runner_image() -> None:
    api = ApiSettings(image_registry=None)
    core = Settings(gcpbatch={"runner_image": f"{REGISTRY}/batch-runner@{DIGEST}"})
    assert batch_registry(api, core) == REGISTRY
    assert batch_registry(ApiSettings(image_registry="r/x/y"), core) == "r/x/y"
    with pytest.raises(ImagePublishError, match="image_registry_unset"):
        batch_registry(api, Settings(gcpbatch={"runner_image": None}))


async def test_a_missing_docker_is_infra_not_a_gone_image() -> None:
    # `sh -c "docker ..."` with docker absent exits 127 ("docker: not found").
    # That must be an infra failure, not a gone image that refuses a submission.
    registry = FakeShell(
        ("imagetools inspect", ShellResult(127, "", "sh: docker: not found"))
    )
    with pytest.raises(ImagePublishError, match="command_start_failed"):
        await publisher(FakeShell(), registry).registry_digest(f"{REGISTRY}/ds-env:1")


async def test_a_missing_credential_helper_is_infra_not_a_gone_image() -> None:
    """A concurrent claim must not fail live images: buildx prints "not found" when its
    credential helper is missing, which says nothing about the manifest."""
    registry = FakeShell(
        (
            "imagetools inspect",
            ShellResult(
                1,
                "",
                'error getting credentials - err: exec: "docker-credential-gcloud": '
                "executable file not found in $PATH",
            ),
        )
    )
    with pytest.raises(ImagePublishError) as exc:
        await publisher(FakeShell(), registry).registry_digest(f"{REGISTRY}/ds-env:1")
    assert exc.value.code == "registry_unreachable"


async def test_ssh_exit_255_names_the_build_host(monkeypatch) -> None:
    async def down(argv: list[str], *, timeout: float) -> ShellResult:
        return ShellResult(255, "", "ssh: connect to host beast: No route")

    monkeypatch.setattr(di, "_run_argv", down)
    with pytest.raises(ImagePublishError) as exc:
        await SshShell("beast").run("true")
    assert exc.value.code == "build_host_unreachable"
    assert "beast" in exc.value.detail


async def test_heartbeating_shell_reports_while_a_command_runs() -> None:
    class Slow:
        async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
            await asyncio.sleep(0.05)
            return OK

    beats: list[str] = []
    result = await HeartbeatingShell(Slow(), beats.append, interval=0.01).run("x")
    assert result.ok and len(beats) >= 2


async def test_preflight_starts_the_publish_workflow_and_names_it() -> None:
    started: list[str] = []

    async def start(dataset: str) -> tuple[str, str | None]:
        started.append(dataset)
        return f"dataset-images-{dataset}", "run-1"

    reasons, workflow = await _unmapped_reasons(
        ["ds-env:1", "ds-grader:1"], "ds", start
    )
    assert started == ["ds"]
    assert reasons[0].startswith("image 'ds-env:1' is local-only")
    assert reasons[-1] == (
        "publishing 'ds' images now (workflow dataset-images-ds); "
        "resubmit when it completes"
    )
    assert workflow == ("dataset-images-ds", "run-1")


async def test_preflight_without_a_publisher_points_at_the_cli() -> None:
    reasons, workflow = await _unmapped_reasons(["ds-env:1"], "ds", None)
    assert reasons[-1] == "run `ge-ingest dataset-images publish ds`"
    assert workflow is None


async def test_preflight_survives_an_unreachable_publisher() -> None:
    async def down(dataset: str) -> tuple[str, str | None]:
        raise ConnectionError("temporal 7233 refused")

    reasons, workflow = await _unmapped_reasons(["ds-env:1"], "ds", down)
    assert (
        "auto-publish unavailable: ConnectionError: temporal 7233 refused"
        in reasons[-1]
    )
    assert workflow is None


# --- Devin pass 1 on #133 -----------------------------------------------------


async def test_cancelling_the_heartbeating_shell_ends_the_command() -> None:
    started, finished = asyncio.Event(), asyncio.Event()

    class Hang:
        async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
            started.set()
            try:
                await asyncio.sleep(60)
            finally:
                finished.set()
            return OK

    runner = asyncio.ensure_future(
        HeartbeatingShell(Hang(), lambda _: None, interval=0.01).run("build")
    )
    await started.wait()
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner
    assert finished.is_set()


async def test_run_argv_cancelled_during_spawn_kills_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel during spawn while a child holds both pipes open."""
    create = asyncio.create_subprocess_exec
    spawned: asyncio.Future[asyncio.subprocess.Process] = asyncio.Future()
    release = asyncio.Event()

    async def hold_spawn(*args, **kwargs) -> asyncio.subprocess.Process:
        """Keep creation pending until the caller cancels the runner."""
        process = await create(*args, **kwargs)
        spawned.set_result(process)
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", hold_spawn)
    command = (
        "import os, signal\n"
        "if not os.fork(): print(os.getpid(), flush=True)\n"
        "signal.pause()"
    )
    runner = asyncio.create_task(
        di._run_argv([sys.executable, "-c", command], timeout=60)
    )
    process = await spawned
    try:
        assert process.stdout is not None and process.stderr is not None
        child = int(await process.stdout.readline())
        runner.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await runner
        assert process.returncode == -signal.SIGKILL
        assert process.stdout.at_eof() and process.stderr.at_eof()
        if not _is_zombie(child):
            with pytest.raises(ProcessLookupError):
                os.kill(child, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


async def test_cancelled_run_argv_kills_its_subprocess(tmp_path: Path) -> None:
    process_group = tmp_path / "process-group"
    child = tmp_path / "child"
    runner = asyncio.ensure_future(
        di._run_argv(
            [
                "sh",
                "-c",
                'echo $$ > "$1"; sleep 30 & echo $! > "$2"; wait',
                "sh",
                str(process_group),
                str(child),
            ],
            timeout=60,
        )
    )
    async with asyncio.timeout(5):
        while not (process_group.exists() and child.exists()):
            await asyncio.sleep(0.01)
    group_id = int(process_group.read_text())
    child_id = int(child.read_text())

    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, timeout=5)
    # The leader was reaped by _run_argv; the grandchild may linger as a zombie
    # where PID 1 does not reap adopted children, so "dead" includes zombie.
    with pytest.raises(ProcessLookupError):
        os.kill(group_id, 0)
    await _wait_until_dead(child_id)


@pytest.mark.parametrize(
    "registry", [None, REGISTRY, REGISTRY + "/nested", REGISTRY.rsplit("/", 1)[0]]
)
def test_signed_runner_authority_refuses_shared_dataset_registry(registry) -> None:
    """Protected catalog publication refuses the configured runner registry scope."""
    core = Settings(
        gcpbatch={"runner_image": REGISTRY + "/batch-runner:main"},
        runner_publication={"public_key_file": "/etc/ge/runner-publication-public.pem"},
    )
    with pytest.raises(ImagePublishError, match="image_registry_runner_scope"):
        batch_registry(ApiSettings(image_registry=registry), core)


def test_signed_runner_authority_allows_separate_dataset_registry() -> None:
    """Dataset publishing uses an explicitly separate Artifact Registry repository."""
    core = Settings(
        gcpbatch={"runner_image": REGISTRY + "/batch-runner:main"},
        runner_publication={"public_key_file": "/etc/ge/runner-publication-public.pem"},
    )
    registry = "us-east1-docker.pkg.dev/p/ge-datasets"
    assert batch_registry(ApiSettings(image_registry=registry), core) == registry


def _is_zombie(pid: int) -> bool:
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return state.startswith("Z")


async def _wait_until_dead(pid: int) -> None:
    async with asyncio.timeout(5):
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            if _is_zombie(pid):
                return
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("bad", ["../etc", "/abs", "a/../../b", "", "."])
def test_dataset_dir_never_escapes_the_catalog(bad: str) -> None:
    with pytest.raises(ImagePublishError, match="catalog_path_forbidden"):
        di.contained_dataset_dir(PurePosixPath("/catalog"), bad)
    assert (
        di.contained_dataset_dir(PurePosixPath("/catalog"), "ds/sub")
        == "/catalog/ds/sub"
    )


async def _definition(session, catalog_dataset_id: str, root: str) -> None:
    """One active pipeline definition whose catalog directory is *root*."""
    from uuid import uuid4

    from ge_api.db.tables.dataset_pipelines import DatasetPipelineDefinition

    session.add(
        DatasetPipelineDefinition(
            definition_id=uuid4(),
            catalog_dataset_id=catalog_dataset_id,
            dataset_root=root,
            tasks_path=f"{root}/tasks",
            manifest_path=f"{root}/tasks/dataset.toml",
            task_index_path=f"{root}/task-index.json",
            source_id="example/source",
            source_revision="r1",
            family="example",
            readiness="runnable",
            task_count=1,
            adapter_name="catalog-adoption",
            adapter_version="1",
            mapping_digest="sha256:" + "a" * 64,
            catalog_digest="sha256:" + "b" * 64,
            blocked_reasons=[],
        )
    )
    await session.flush()


async def _imported(session, catalog_dataset_id: str, org: str, seed: str) -> None:
    """One stored task of *org*, imported through *catalog_dataset_id*'s publication."""
    from dataset_reads_api_support import _member, _publication

    from ge_api.db.tables.canonical_datasets import CanonicalDatasetTask
    from ge_core.models.review import ReviewState

    dataset_id = await _publication(
        session, name=catalog_dataset_id, seed=seed, task_count=1
    )
    task = await _member(session, dataset_id, ordinal=0, seed=seed)
    task.org = org
    task.state = ReviewState.ACCEPTED
    member = await session.get(CanonicalDatasetTask, (dataset_id, 0))
    assert member is not None
    member.harbor_name = f"{org}/{task.name}"
    await session.flush()


# --- Devin pass 2 on #133 -----------------------------------------------------


async def test_forced_and_plain_publishes_have_their_own_ids_and_are_reused() -> None:
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
    from ge_core.config import TemporalSettings

    class Busy:
        started: list[str] = []

        async def start_workflow(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            if kwargs["id"] in self.started:
                raise WorkflowAlreadyStartedError(
                    kwargs["id"], "DatasetImagesWorkflow", run_id="run-existing"
                )
            self.started.append(kwargs["id"])

            class _Handle:
                result_run_id = f"run-{len(self.started)}"

            return _Handle()

    client = TemporalDatasetWorkflowClient(TemporalSettings(), client=Busy())  # type: ignore[arg-type]
    first = await client.start_images("ds")
    assert first.workflow_id == "dataset-images/plain/ds"
    assert first.run_id == "run-1"  # a fresh start binds to the run it created
    forced = await client.start_images("ds", force=True)
    assert forced.workflow_id == "dataset-images/force/ds"
    # A second start of a running id reuses it and binds to the run already going.
    again = await client.start_images("ds")
    assert again.workflow_id == "dataset-images/plain/ds"
    assert again.run_id == "run-existing"
    assert (await client.start_images("ds", force=True)).run_id == "run-existing"
    # A dataset literally named `ds-force` is its own run, not an alias of the above.
    assert (
        await client.start_images("ds-force")
    ).workflow_id == "dataset-images/plain/ds-force"
    assert Busy.started == [
        "dataset-images/plain/ds",
        "dataset-images/force/ds",
        "dataset-images/plain/ds-force",
    ]


def _ready_publisher(registry: FakeShell, build: FakeShell) -> DatasetImagePublisher:
    return publisher(build, registry)


async def _readiness(monkeypatch, refs, mapping, registry, build):
    """Read image readiness for the synthetic catalog-backed dataset."""
    from unittest.mock import AsyncMock

    async def _refs(*_a, **_k):
        return list(refs), [], {}

    async def _mapping(*_a, **_k):
        return dict(mapping)

    async def _associated(*_a, **_k):
        """The synthetic readiness dataset is catalog-backed."""
        return True

    monkeypatch.setattr(di, "_dataset_image_inventory", _refs)
    monkeypatch.setattr(di, "current_mapping", _mapping)
    monkeypatch.setattr(di, "_catalog_associated", _associated)
    return await di.dataset_images_ready(
        AsyncMock(),
        AsyncMock(),
        _ready_publisher(registry, build),
        dataset="example",
        dataset_dir="example",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=build,
        bundle_root=Path("/tmp/bundles"),
    )


async def test_dataset_images_ready_when_every_reference_is_live(monkeypatch) -> None:
    mapped_ref = f"{REGISTRY}/a-env@{DIGEST}"
    registry = FakeShell(("@sha256:", ShellResult(0, DIGEST, "")))
    readiness = await _readiness(
        monkeypatch, ["a-env:1"], {"a-env:1": mapped_ref}, registry, FakeShell()
    )
    assert readiness.ready is True
    assert readiness.not_ready == ()
    assert readiness.images[0].action == "mapped"


async def test_dataset_images_ready_names_an_unpublished_image(monkeypatch) -> None:
    # No row, not in the registry, not on the build host, no build.sh -> unbuildable.
    registry = FakeShell(("imagetools inspect", MISSING))
    build = FakeShell(
        ("docker image inspect", MISSING),
        ("test -x", ShellResult(1, "", "")),
    )
    readiness = await _readiness(monkeypatch, ["a-env:1"], {}, registry, build)
    assert readiness.ready is False
    assert [i.reference for i in readiness.not_ready] == ["a-env:1"]
    assert readiness.images[0].detail == "image_unbuildable"


async def test_dataset_images_ready_flags_a_stale_row(monkeypatch) -> None:
    # The hil-bench case: a row maps the reference, but that digest is gone from
    # the registry; the live tag is re-recordable, so the plan is "record", not
    # "mapped" -> not ready. A DB row alone must not read as runnable.
    mapped_ref = f"{REGISTRY}/a-env@{DIGEST}"
    registry = FakeShell(
        ("@sha256:", MISSING),  # the mapped digest is gone
        ("a-env:1", ShellResult(0, DIGEST, "")),  # the tag still resolves
    )
    readiness = await _readiness(
        monkeypatch, ["a-env:1"], {"a-env:1": mapped_ref}, registry, FakeShell()
    )
    assert readiness.ready is False
    assert readiness.images[0].action == "record"


async def test_image_liveness_reports_a_gone_image() -> None:
    ref = f"{REGISTRY}/a@{DIGEST}"
    registry = FakeShell((f"{REGISTRY}/a@", MISSING))
    check = di.image_liveness_via(publisher(FakeShell(), registry))
    assert await check({ref}) == {ref}


async def test_image_liveness_fails_open_on_a_registry_error() -> None:
    # First lookup records a gone image, the next raises -> the whole batch fails
    # open, regardless of set iteration order (a flaky registry never refuses).
    calls: list[int] = []

    class _StubPublisher:
        async def registry_digest(self, _reference: str) -> str | None:
            calls.append(1)
            if len(calls) == 1:
                return None  # the first image is gone
            raise ImagePublishError("registry_unreachable", "down")

    check = di.image_liveness_via(_StubPublisher())  # type: ignore[arg-type]
    assert await check({f"{REGISTRY}/a@sha256:1", f"{REGISTRY}/b@sha256:2"}) == set()
    assert len(calls) == 2  # recorded the gone one, then stopped at the error


async def test_run_argv_normalizes_a_subprocess_start_failure() -> None:
    # A missing binary raises OSError from create_subprocess_exec; it must
    # surface as an ImagePublishError so the fail-open / retry / abort contracts
    # apply instead of a raw 500 leaking to the caller.
    with pytest.raises(ImagePublishError, match="command_start_failed"):
        await di._run_argv(["/nonexistent/ge-probe-binary-xyz"], timeout=5)


def test_dataset_suffix_pattern_escapes_like_wildcards() -> None:
    # `foo%` must not match unrelated datasets: the name's wildcards are escaped.
    assert di._dataset_suffix_pattern("foo%_bar") == "%/foo\\%\\_bar"
    assert di._dataset_suffix_pattern("plain") == "%/plain"


async def test_submit_probes_fail_open_when_every_slot_is_busy(monkeypatch) -> None:
    # Submit-time probes run while a request holds a DB connection: with every
    # bounded slot taken, fail open at once rather than queue on that connection.
    calls: list[int] = []

    class _StubPublisher:
        async def registry_digest(self, _reference: str) -> str | None:
            calls.append(1)
            return None

    monkeypatch.setattr(di, "_SUBMIT_PROBES", di._ProbeBudget(slots=0, seconds=30.0))
    check = di.image_liveness_via(_StubPublisher())  # type: ignore[arg-type]
    assert await check({f"{REGISTRY}/a@sha256:1"}) == set()
    assert calls == []  # never probed


async def test_submit_probes_fail_open_past_the_budget(monkeypatch) -> None:
    class _SlowPublisher:
        async def registry_digest(self, _reference: str) -> str | None:
            await asyncio.sleep(10)
            return None

    monkeypatch.setattr(di, "_SUBMIT_PROBES", di._ProbeBudget(slots=4, seconds=0.05))
    check = di.image_liveness_via(_SlowPublisher())  # type: ignore[arg-type]
    assert await check({f"{REGISTRY}/a@sha256:1"}) == set()  # slow -> fail open
    assert di._SUBMIT_PROBES.active == 0  # the slot was released


async def test_image_liveness_strict_reports_a_gone_image() -> None:
    ref = f"{REGISTRY}/a@{DIGEST}"
    registry = FakeShell((f"{REGISTRY}/a@", MISSING))
    check = di.image_liveness_strict(publisher(FakeShell(), registry))
    assert await check({ref}) == {ref}


async def test_image_liveness_strict_propagates_a_registry_error() -> None:
    # Unlike the submit-time helper, inventory must not fail open: a registry
    # error propagates so Temporal retries rather than masking a dead image.
    class _StubPublisher:
        async def registry_digest(self, _reference: str) -> str | None:
            raise ImagePublishError("registry_unreachable", "down")

    check = di.image_liveness_strict(_StubPublisher())  # type: ignore[arg-type]
    with pytest.raises(ImagePublishError, match="registry_unreachable"):
        await check({f"{REGISTRY}/a@sha256:1"})


async def test_image_liveness_strict_heartbeats_each_probe() -> None:
    beats: list[str] = []

    class _StubPublisher:
        async def registry_digest(self, _reference: str) -> str | None:
            return DIGEST  # all live

    check = di.image_liveness_strict(_StubPublisher(), beats.append)  # type: ignore[arg-type]
    assert await check({f"{REGISTRY}/a@sha256:1", f"{REGISTRY}/b@sha256:2"}) == set()
    assert len(beats) == 2  # one heartbeat per reference, so a long batch stays alive


async def test_dataset_images_ready_rejects_an_unknown_dataset(monkeypatch) -> None:
    # A typo names no images; without the existence gate it would read as
    # vacuously ready and silently pass the CI/launcher gate.
    async def _unknown(*_a, **_k):
        return False

    monkeypatch.setattr(di, "_dataset_is_known", _unknown)
    with pytest.raises(ImagePublishError, match="dataset_unknown"):
        await _readiness(monkeypatch, [], {}, FakeShell(), FakeShell())


async def test_dataset_images_ready_allows_a_known_dataset_with_no_images(
    monkeypatch,
) -> None:
    # A real dataset that legitimately declares no images is ready, not rejected.
    async def _known(*_a, **_k):
        return True

    monkeypatch.setattr(di, "_dataset_is_known", _known)
    readiness = await _readiness(monkeypatch, [], {}, FakeShell(), FakeShell())
    assert readiness.ready is True
    assert readiness.images == ()


async def test_dataset_images_ready_aborts_on_a_registry_outage(monkeypatch) -> None:
    # A registry outage must abort the sweep, not record one not-ready result and
    # re-hit the 120s timeout on every remaining reference of a large dataset.
    outage = FakeShell(("imagetools inspect", ShellResult(1, "", "connection refused")))
    with pytest.raises(ImagePublishError, match="registry_unreachable"):
        await _readiness(monkeypatch, ["a-env:1"], {}, outage, FakeShell())


async def test_dataset_images_ready_aborts_on_a_build_host_outage(monkeypatch) -> None:
    """Abort readiness after the first build-host connectivity failure."""
    # A build-host SSH outage is a connectivity failure too: it must abort the
    # sweep, not stall on the SSH timeout once per reference.
    from unittest.mock import AsyncMock

    async def _refs(*_a, **_k):
        return ["a-env:1", "b-env:1"], [], {}

    async def _mapping(*_a, **_k):
        return {}

    async def _boom(*_a, **_k):
        """Report a build-host outage through the planning pass."""
        yield ImagePublishError("build_host_unreachable", "ssh down")

    monkeypatch.setattr(di, "_dataset_image_inventory", _refs)
    monkeypatch.setattr(di, "current_mapping", _mapping)
    pub = _ready_publisher(FakeShell(), FakeShell())
    monkeypatch.setattr(pub, "plans", _boom)
    with pytest.raises(ImagePublishError, match="build_host_unreachable"):
        await di.dataset_images_ready(
            AsyncMock(),
            AsyncMock(),
            pub,
            dataset="example",
            dataset_dir="example",
            catalog_root=PurePosixPath("/catalog"),
            build_shell=FakeShell(),
            bundle_root=Path("/tmp/bundles"),
        )


@pytest.mark.parametrize("actual", [None, "sha256:" + "b" * 64, DIGEST])
async def test_source_readiness_probes_exact_task_digest_once(monkeypatch, actual):
    from unittest.mock import AsyncMock

    target = f"{REGISTRY}/approved@{DIGEST}"
    inventory = AsyncMock(
        return_value=(
            [],
            ["task/environment/main"],
            {
                "task/source/shared:latest": target,
                "other-task/source/other:1": target,
            },
        )
    )
    mapping = AsyncMock(return_value={})
    monkeypatch.setattr(di, "_dataset_image_inventory", inventory)
    monkeypatch.setattr(di, "_dataset_is_known", AsyncMock(return_value=True))
    monkeypatch.setattr(di, "current_mapping", mapping)
    pub = _ready_publisher(FakeShell(), FakeShell())
    probe = AsyncMock(return_value=actual)
    monkeypatch.setattr(pub, "registry_digest", probe)
    result = await di.dataset_images_ready(
        AsyncMock(),
        AsyncMock(),
        pub,
        dataset="example",
        dataset_dir="example",
        catalog_root=PurePosixPath("/catalog"),
        build_shell=FakeShell(),
        bundle_root=Path("/tmp/bundles"),
    )
    assert result.ready is (actual == DIGEST)
    assert len(result.not_ready) == (0 if actual == DIGEST else 2)
    assert result.images[-1].action == "build_on_run"
    assert result.images[0].detail == target
    probe.assert_awaited_once_with(target)
    assert inventory.await_count == 1
    assert mapping.call_args.args[1] == []


async def test_source_readiness_aborts_registry_outage(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        di,
        "_dataset_image_inventory",
        AsyncMock(
            return_value=(
                [],
                [],
                {
                    "task/source/shared:latest": f"{REGISTRY}/approved@{DIGEST}",
                },
            )
        ),
    )
    monkeypatch.setattr(di, "_dataset_is_known", AsyncMock(return_value=True))
    monkeypatch.setattr(di, "current_mapping", AsyncMock(return_value={}))
    pub = _ready_publisher(FakeShell(), FakeShell())
    monkeypatch.setattr(
        pub,
        "registry_digest",
        AsyncMock(side_effect=ImagePublishError("registry_unreachable", "down")),
    )
    with pytest.raises(ImagePublishError, match="registry_unreachable"):
        await di.dataset_images_ready(
            AsyncMock(),
            AsyncMock(),
            pub,
            dataset="example",
            dataset_dir="example",
            catalog_root=PurePosixPath("/catalog"),
            build_shell=FakeShell(),
            bundle_root=Path("/tmp/bundles"),
        )


async def test_liveness_via_the_dataset_queue_asks_the_dataset_worker(
    monkeypatch,
) -> None:
    """D7: the main VM has neither docker nor ssh to beast, so beast probes."""
    from ge_api.services import temporal_control

    gone, live = f"{REGISTRY}/a@{DIGEST}", f"{REGISTRY}/b@{DIGEST}"
    asked: list[tuple[str, set[str]]] = []

    class Queue:
        def __init__(self, queue: str) -> None:
            self.queue = queue

        async def probe_liveness(self, references: set[str]) -> set[str]:
            asked.append((self.queue, references))
            return {gone}

    def local_shell() -> None:
        raise AssertionError("the probe must not run on this host")

    monkeypatch.setattr(
        temporal_control,
        "dataset_workflow_client",
        lambda settings: Queue(settings.dataset_task_queue),
    )
    monkeypatch.setattr(di, "LocalShell", local_shell)
    core = Settings(temporal=TemporalSettings(dataset_task_queue="ge-dataset-publish"))
    api = ApiSettings(image_liveness_check=True, image_liveness_via_dataset_queue=True)

    check = di.image_liveness_from_settings(api, core)

    assert check is not None
    assert await check({gone, live}) == {gone}
    assert asked == [("ge-dataset-publish", {gone, live})]


async def test_liveness_via_the_dataset_queue_fails_open_when_beast_is_away(
    monkeypatch,
) -> None:
    from ge_api.services import temporal_control

    class Away:
        async def probe_liveness(self, references: set[str]) -> set[str]:
            raise ImagePublishError("registry_unreachable", "no dataset worker")

    monkeypatch.setattr(
        temporal_control, "dataset_workflow_client", lambda settings: Away()
    )
    api = ApiSettings(image_liveness_check=True, image_liveness_via_dataset_queue=True)

    check = di.image_liveness_from_settings(api, Settings())

    assert check is not None
    assert await check({f"{REGISTRY}/a@{DIGEST}"}) == set()
    assert di._SUBMIT_PROBES.active == 0


def test_nested_runner_paths_protect_the_whole_artifact_registry_repository():
    """Catalog writes cannot target a sibling image inside the runner IAM repository."""
    image = REGISTRY + "/nested/batch-runner:main"
    core = Settings(
        gcpbatch={"runner_image": image},
        runner_publication={"public_key_file": "/etc/ge/public.pem"},
    )
    with pytest.raises(ImagePublishError, match="image_registry_runner_scope"):
        batch_registry(ApiSettings(image_registry=REGISTRY + "/datasets"), core)


@pytest.mark.parametrize("runner_port", ["", ":443", ":8443"])
@pytest.mark.parametrize("catalog_port", ["", ":443", ":8443"])
@pytest.mark.parametrize("path", ["p/runners", "p/runners/datasets", "p"])
def test_catalog_registry_refuses_artifact_repository_port_aliases(
    runner_port, catalog_port, path
) -> None:
    """Ports cannot split one Artifact Registry repository's IAM write scope."""
    host = "us-east1-docker.pkg.dev"
    core = Settings(
        gcpbatch={"runner_image": f"{host}{runner_port}/p/runners/batch-runner:main"},
        runner_publication={"public_key_file": "/etc/ge/public.pem"},
    )
    registry = f"{host}{catalog_port}/{path}"
    with pytest.raises(ImagePublishError, match="image_registry_runner_scope"):
        batch_registry(ApiSettings(image_registry=registry), core)


@pytest.mark.parametrize("runner_port", ["", ":443", ":8443"])
@pytest.mark.parametrize("catalog_port", ["", ":443", ":8443"])
def test_catalog_registry_allows_distinct_artifact_repository_with_ports(
    runner_port, catalog_port
) -> None:
    """A separate IAM repository remains authorized with its original port spelling."""
    host = "us-east1-docker.pkg.dev"
    core = Settings(
        gcpbatch={"runner_image": f"{host}{runner_port}/p/runners/batch-runner:main"},
        runner_publication={"public_key_file": "/etc/ge/public.pem"},
    )
    registry = f"{host}{catalog_port}/p/datasets"
    assert batch_registry(ApiSettings(image_registry=registry), core) == registry


def test_catalog_registry_uses_only_current_gcp_runner_configuration() -> None:
    """The retired AWS settings are not required to authorize catalog destinations."""
    from types import SimpleNamespace

    configured = Settings(
        gcpbatch={"runner_image": REGISTRY + "/batch-runner:main"},
        runner_publication={"public_key_file": "/etc/ge/public.pem"},
    )
    core = SimpleNamespace(
        gcpbatch=configured.gcpbatch, runner_publication=configured.runner_publication
    )
    registry = "us-east1-docker.pkg.dev/p/datasets"
    assert batch_registry(ApiSettings(image_registry=registry), core) == registry


class _StallingShell:
    """Times out the first `stalls` commands, then answers with `result`."""

    def __init__(self, stalls: int, result: ShellResult) -> None:
        self.stalls, self.result = stalls, result
        self.timeouts: list[float] = []

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        self.timeouts.append(timeout)
        if len(self.timeouts) <= self.stalls:
            raise ImagePublishError("command_timeout", command[:60])
        return self.result


async def test_a_registry_lookup_that_stalls_is_cut_short_and_tried_again() -> None:
    """A lookup the registry never answers is retried, each try capped at 25 s."""
    digest = "sha256:" + "a" * 64
    shell = _StallingShell(1, ShellResult(0, digest + "\n", ""))

    found = await publisher(FakeShell(), shell).registry_digest(f"{REGISTRY}/ds-env:1")

    assert found == digest
    assert shell.timeouts == [25, 25]


async def test_a_lookup_that_keeps_stalling_ends_in_command_timeout() -> None:
    """The retries are bounded: three stalls in a row raise the same coded error."""
    shell = _StallingShell(99, ShellResult(0, "", ""))

    with pytest.raises(ImagePublishError) as exc:
        await publisher(FakeShell(), shell).registry_digest(f"{REGISTRY}/ds-env:1")

    assert exc.value.code == "command_timeout"
    assert len(shell.timeouts) == 3


async def test_a_lookup_answer_is_never_retried() -> None:
    """Not found, unreachable and a missing docker answer at once, tried once."""
    for answer in (
        MISSING,
        ShellResult(1, "", "unauthorized"),
        ShellResult(127, "", ""),
    ):
        shell = _StallingShell(0, answer)
        with contextlib.suppress(ImagePublishError):
            await publisher(FakeShell(), shell).registry_digest(f"{REGISTRY}/ds-env:1")
        assert len(shell.timeouts) == 1


async def test_the_submit_time_probe_makes_one_attempt_and_fails_open(
    monkeypatch,
) -> None:
    """A submit-time probe makes one capped attempt, then fails open."""
    shell = _StallingShell(99, ShellResult(0, "", ""))
    monkeypatch.setattr(di, "LocalShell", lambda: shell)
    api = ApiSettings(image_liveness_check=True, image_registry=REGISTRY)

    probe = di.image_liveness_from_settings(api, Settings())

    assert probe is not None
    assert await probe({f"{REGISTRY}/ds-env:1"}) == set()
    assert shell.timeouts == [25]
