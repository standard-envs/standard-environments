import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_image_sources import source_task

from ge_core.harbor.image_build import (
    TOOL_PROXY_ARG,
    TaskImageBuilder,
    TaskImageBuildError,
    TaskImageBuildSetupError,
)
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.source_network import BuildNetworkPolicy


def network_command_result(args):
    if args[:2] == ("image", "inspect"):
        return "sha256:" + "a" * 64
    if args[0] == "inspect":
        name = args[-1].removesuffix("-proxy").removesuffix("-netns")
        return json.dumps({name + "-network": {"IPAddress": "172.18.0.2"}})
    return ""


@pytest.mark.docker
@pytest.mark.asyncio
async def test_real_verifier_dependency_build_and_cleanup(tmp_path):
    sources = inspect_image_sources(source_task(tmp_path / "task"))
    builder = TaskImageBuilder(sources, "tests", tmp_path / "evidence.jsonl")
    try:
        images = await builder.build(300)
        output = await builder.command(
            "run",
            "--rm",
            images["main"],
            "sh",
            "-c",
            "cat /environment-built /tests-built",
        )
        assert output == "environment\ntests\n"
        records = [
            json.loads(line) for line in builder.evidence.read_text().splitlines()
        ]
        assert len([r for r in records if r.get("status") == "built"]) == 2
    finally:
        await builder.close()
    assert not builder.root.exists()
    assert not (
        await builder.command("image", "ls", "--quiet", f"{builder.name}:*")
    ).strip()
    assert builder.name not in await builder.command(
        "buildx", "ls", "--format", "{{.Name}}"
    )


@pytest.mark.asyncio
async def test_build_failure_is_task_scoped_and_does_not_push(tmp_path, monkeypatch):
    sources = inspect_image_sources(source_task(tmp_path / "task"))
    one = TaskImageBuilder(sources, "environment", tmp_path / "one.jsonl")
    two = TaskImageBuilder(sources, "environment", tmp_path / "two.jsonl")
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("buildx", "build"):
            raise TaskImageBuildError("recipe failed")
        return network_command_result(args)

    monkeypatch.setattr(one, "command", command)
    try:
        with pytest.raises(TaskImageBuildError):
            await one.build(10)
    finally:
        await one.close()
        await two.close()
    assert one.name != two.name
    assert not any("--push" in call or "--cache-to" in call for call in calls)
    assert ("buildx", "rm", "--force", one.name) in calls


@pytest.mark.docker
@pytest.mark.asyncio
async def test_harbor_environment_uses_built_image(tmp_path):
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from ge_core.harbor.source_environment import SourceDockerEnvironment

    root = source_task(tmp_path / "task")
    paths = TrialPaths(tmp_path / "trial")
    paths.trial_dir.mkdir()
    env = SourceDockerEnvironment(
        environment_dir=root / "tests",
        environment_name="ge265-test",
        session_id="ge265-" + tmp_path.name,
        trial_paths=paths,
        task_env_config=EnvironmentConfig(build_timeout_sec=300),
    )
    try:
        await env.start(force_build=False)
        result = await env.exec("cat /environment-built /tests-built")
        assert result.stdout == "environment\ntests\n"
    finally:
        await env.stop(delete=True)
    assert not env._source_builder


@pytest.mark.asyncio
async def test_cancelled_build_and_recovery_clean_only_owned_resources(
    tmp_path, monkeypatch
):
    import asyncio

    from ge_core.harbor.image_build import cleanup_image_builds

    sources = inspect_image_sources(source_task(tmp_path / "task"))
    state = tmp_path / "private-build-state"
    builder = TaskImageBuilder(sources, "environment", tmp_path / "events.jsonl", state)
    calls = []
    building = asyncio.Event()

    async def command(self, *args, **kwargs):
        calls.append(args)
        if args[:2] == ("buildx", "build"):
            building.set()
            await asyncio.Event().wait()
        return network_command_result(args)

    monkeypatch.setattr(TaskImageBuilder, "command", command)
    task = asyncio.create_task(builder.build(30))
    await asyncio.wait_for(building.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await cleanup_image_builds(state)
    assert not builder.root.exists()
    assert ("buildx", "rm", "--force", builder.name) in calls
    assert all("prune" not in call for call in calls)
    await cleanup_image_builds(state)


@pytest.mark.docker
@pytest.mark.harbor
@pytest.mark.asyncio
async def test_harbor_scores_one_task_when_a_sibling_build_fails(tmp_path):
    import asyncio
    import sys

    import yaml

    good = source_task(tmp_path / "good")
    bad = source_task(tmp_path / "bad")
    for root in (good, bad):
        (root / "instruction.md").write_text(
            "Do nothing; this tests environment preparation."
        )
        (root / "tests/test.sh").write_text(
            "#!/bin/bash\nset -eu\ncat /environment-built /tests-built\n"
            "mkdir -p /logs/verifier\necho 1 > /logs/verifier/reward.txt\n"
        )
        with (root / "tests/Dockerfile").open("a") as stream:
            stream.write("COPY test.sh /tests/test.sh\n")
    (bad / "environment/Dockerfile").write_text("FROM alpine:3.22\nRUN exit 17\n")
    config = tmp_path / "job.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "job_name": "source-integration",
                "jobs_dir": str(tmp_path / "jobs"),
                "n_concurrent_trials": 2,
                "agents": [{"name": "nop"}],
                "tasks": [{"path": str(good)}, {"path": str(bad)}],
                "environment": {
                    "type": "docker",
                    "import_path": (
                        "ge_core.harbor.source_environment:SourceDockerEnvironment"
                    ),
                },
            }
        )
    )
    process = await asyncio.create_subprocess_exec(
        str(Path(sys.executable).with_name("harbor")),
        "run",
        "-c",
        str(config),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 240)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    results = [
        json.loads(p.read_text())
        for p in (tmp_path / "jobs/source-integration").glob("*/result.json")
    ]
    assert len(results) == 2, output.decode(errors="replace")
    good_result = next(r for r in results if r["task_name"] == "good")
    bad_result = next(r for r in results if r["task_name"] == "bad")
    assert good_result["exception_info"] is None, good_result
    assert good_result["verifier_result"]["rewards"] == {"reward": 1.0}
    assert bad_result["exception_info"]["exception_type"] == "TaskImageBuildError"
    assert bad_result["verifier_result"] is None


@pytest.mark.docker
@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
async def test_real_interrupted_build_removes_builder_and_cache(tmp_path, interrupt):
    import asyncio

    root = source_task(tmp_path / "task")
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\nRUN sleep 60\n")
    builder = TaskImageBuilder(
        inspect_image_sources(root), "environment", tmp_path / "build.jsonl"
    )
    try:
        if interrupt == "timeout":
            with pytest.raises(TaskImageBuildError, match="environment:.*timed out"):
                await builder.build(3)
        else:
            task = asyncio.create_task(builder.build(120))
            for _ in range(100):
                if (
                    builder.evidence.exists()
                    and '"building"' in builder.evidence.read_text()
                ):
                    break
                await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        await builder.close()
    assert not builder.root.exists()
    assert builder.name not in await builder.command(
        "buildx", "ls", "--format", "{{.Name}}"
    )


@pytest.mark.asyncio
async def test_interrupted_journal_replacement_preserves_recoverable_state(
    tmp_path, monkeypatch
):
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "events.jsonl",
    )
    before = builder.journal.read_bytes()

    def interrupted(*args):
        raise OSError("interrupted before atomic replacement")

    monkeypatch.setattr(Path, "replace", interrupted)
    try:
        builder.created = True
        with pytest.raises(OSError):
            builder.save()
        assert builder.journal.read_bytes() == before
    finally:
        builder.created = False
        await builder.close()


@pytest.mark.asyncio
async def test_one_broken_recovery_record_does_not_prevent_sibling_cleanup(tmp_path):
    import shutil

    from ge_core.harbor.image_build import cleanup_image_builds

    sources = inspect_image_sources(source_task(tmp_path / "task"))
    state = tmp_path / "state"
    broken = TaskImageBuilder(sources, "environment", tmp_path / "bad.jsonl", state)
    good = TaskImageBuilder(sources, "tests", tmp_path / "good.jsonl", state)
    broken.journal.write_text("{")
    try:
        with pytest.raises(TaskImageBuildError, match=broken.name):
            await cleanup_image_builds(state)
        assert not good.root.exists()
    finally:
        shutil.rmtree(broken.root)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["environment", "tests"])
@pytest.mark.parametrize("stage", ["create", "inspect", "build"])
async def test_timeout_and_cleanup_errors_keep_phase_classification(
    tmp_path, monkeypatch, role, stage
):
    import asyncio

    from ge_core.harbor.attempt_outcome import (
        classify_agent_record,
        classify_verifier_phase,
    )

    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        role,
        tmp_path / "events.jsonl",
    )

    async def slow(*args, **kwargs):
        if args[:2] == ("buildx", stage):
            await asyncio.Event().wait()
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", slow)
    expected = TaskImageBuildSetupError if stage != "build" else TaskImageBuildError
    with pytest.raises(expected, match=f"{role}:.*timed out") as error:
        await builder.build(0.01)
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
    assert failure.code == (
        "task_image_build_setup_failed"
        if stage != "build"
        else "task_image_build_failed"
    )
    assert failure.retryable is (stage != "build")

    async def broken(*args, **kwargs):
        raise RuntimeError("cleanup unavailable")

    monkeypatch.setattr(builder, "command", broken)
    with pytest.raises(TaskImageBuildError, match=f"{role}: task image cleanup failed"):
        await builder.close()

    async def recovered(*args, **kwargs):
        return ""

    monkeypatch.setattr(builder, "command", recovered)
    await builder.close()
    assert not builder.root.exists()


@pytest.mark.asyncio
async def test_start_preserves_build_error_when_teardown_also_fails(
    tmp_path, monkeypatch
):
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from ge_core.harbor.source_environment import SourceDockerEnvironment

    root = source_task(tmp_path / "task")
    env = SourceDockerEnvironment(
        environment_dir=root / "environment",
        environment_name="failure",
        session_id="test-failure",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )

    async def broken_build(*args):
        raise TaskImageBuildError("environment: Dockerfile failed")

    async def broken_stop(*args, **kwargs):
        raise RuntimeError("compose teardown failed")

    monkeypatch.setattr(TaskImageBuilder, "build", broken_build)
    monkeypatch.setattr(env, "stop", broken_stop)
    try:
        with pytest.raises(TaskImageBuildError, match="Dockerfile failed"):
            await env.start(False)
    finally:
        await env._source_builder.close()


@pytest.mark.docker
@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["environment", "tests"])
async def test_harbor_alias_consumers_run_fresh_image(tmp_path, role):
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from ge_core.harbor.source_environment import SourceDockerEnvironment

    root = source_task(tmp_path / "task")
    if role == "tests":
        (root / "tests/Dockerfile").unlink()
    (root / role / "docker-compose.yaml").write_text(
        "services:\n  main:\n    image: task-base:1\n"
        "  sibling:\n    image: task-base:1\n    command: [sleep, infinity]\n"
    )
    env = SourceDockerEnvironment(
        environment_dir=root / role,
        environment_name="ge265-alias",
        session_id="ge265-" + tmp_path.name,
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(build_timeout_sec=300),
    )
    try:
        await env.start(False)
        assert (await env.exec("cat /environment-built")).stdout == "environment\n"
        builder = env._source_builder
        assert builder is not None
        assert len(builder.images) == 1
        result = await env._run_docker_compose_command(
            ["exec", "-T", "sibling", "cat", "/environment-built"]
        )
        assert result.stdout == "environment\n"
        overlay = env._source_overlay.read_text()
        assert overlay.count(next(iter(builder.images.values()))) == 2
    finally:
        await env.stop(delete=True)


@pytest.mark.docker
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "instruction",
    [
        "RUN <<'END-DOC'\ncat > /generated <<INNER\nFROM fake:1\nINNER\nEND-DOC\n",
        "RUN [ -n yes ] && cat <<'END-DOC' > /generated\nFROM fake:1\nEND-DOC\n",
    ],
)
async def test_heredoc_build_keeps_task_local_base_context(tmp_path, instruction):
    root = source_task(tmp_path / "task")
    (root / "tests/Dockerfile").write_text("FROM task-base:1\n" + instruction)
    builder = TaskImageBuilder(
        inspect_image_sources(root), "tests", tmp_path / "events.jsonl"
    )
    try:
        images = await builder.build(300)
        assert (
            await builder.command(
                "run", "--rm", images["main"], "cat", "/environment-built", "/generated"
            )
            == "environment\nFROM fake:1\n"
        )
    finally:
        await builder.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["image_failure", "journal_interruption"])
async def test_partial_cleanup_recovers_after_builder_was_removed(
    tmp_path, monkeypatch, interruption
):
    from ge_core.harbor.image_build import cleanup_image_builds

    state = tmp_path / "state"
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "events.jsonl",
        state,
    )
    builder.created = True
    builder.images = {"environment/main": builder.name + ":main"}
    builder.save()
    existing_builders = {builder.name}
    existing_images = set(builder.images.values())
    fail_image = interruption == "image_failure"

    async def command(self, *args, **kwargs):
        nonlocal fail_image
        if args[:2] == ("buildx", "rm"):
            if args[-1] not in existing_builders:
                raise TaskImageBuildError("no builder found")
            existing_builders.remove(args[-1])
            if interruption == "journal_interruption":
                raise KeyboardInterrupt("interrupted before progress was saved")
        elif args[:2] == ("buildx", "ls"):
            return "\n".join(existing_builders)
        elif args[:2] == ("image", "ls"):
            return "sha256:fixture" if args[-1] in existing_images else ""
        elif args[:2] == ("image", "rm"):
            if fail_image:
                fail_image = False
                raise TaskImageBuildError("daemon unavailable")
            existing_images.remove(args[-1])
        return ""

    monkeypatch.setattr(TaskImageBuilder, "command", command)
    with pytest.raises((TaskImageBuildError, KeyboardInterrupt)):
        await builder.close()
    assert not existing_builders
    assert existing_images
    if interruption == "image_failure":
        assert json.loads(builder.journal.read_text())["created"] is False
    await cleanup_image_builds(state)
    assert not existing_images
    assert not builder.root.exists()
    await cleanup_image_builds(state)


@pytest.mark.asyncio
async def test_cleanup_persists_each_completed_image(tmp_path, monkeypatch):
    from ge_core.harbor.image_build import cleanup_image_builds

    state = tmp_path / "state"
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "events.jsonl",
        state,
    )
    builder.images = {"one": builder.name + ":one", "two": builder.name + ":two"}
    builder.save()
    images = set(builder.images.values())
    fail = True

    async def command(self, *args, **kwargs):
        nonlocal fail
        if args[:2] == ("image", "ls"):
            return "id" if args[-1] in images else ""
        if args[:2] == ("image", "rm"):
            if args[-1].endswith(":two") and fail:
                fail = False
                raise TaskImageBuildError("daemon unavailable")
            images.remove(args[-1])
        return ""

    monkeypatch.setattr(TaskImageBuilder, "command", command)
    with pytest.raises(TaskImageBuildError):
        await builder.close()
    assert json.loads(builder.journal.read_text())["images"] == {
        "two": builder.name + ":two"
    }
    await cleanup_image_builds(state)
    assert not images
    assert not builder.root.exists()


_IMPORT_FAILURE = (
    "#20 importing to docker\n"
    f'#20 ERROR: failed to ingest "blobs/sha256/{"a" * 64}": '
    "short read: expected 128 bytes but got 64: unexpected EOF\n"
    "------\n > importing to docker:\n------\n"
    "ERROR: failed to build: failed to solve: Canceled: failed to copy to tar: "
    "rpc error: code = Canceled desc = context canceled\n"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["environment", "tests"])
@pytest.mark.parametrize(
    ("stage", "progress", "retryable"),
    [
        ("create", "", True),
        ("inspect", "", True),
        ("build", "", False),
        ("build", _IMPORT_FAILURE, True),
        ("build", _IMPORT_FAILURE.replace("#20", "#8"), True),
        ("build", _IMPORT_FAILURE.replace("#20 ERROR", "#21 ERROR"), False),
        ("build", _IMPORT_FAILURE.replace("importing to docker", "pull"), False),
        ("build", _IMPORT_FAILURE.replace("got 64", "got 128"), False),
        ("build", _IMPORT_FAILURE.replace("#20 ", "#4 0.1 #20 "), False),
        ("build", "ERROR: failed to solve: Canceled: context canceled", False),
    ],
)
async def test_builder_stage_failure_has_correct_retry_disposition(
    tmp_path, monkeypatch, role, stage, progress, retryable
):
    """Only infrastructure errors go to the existing bounded retry policy."""
    from ge_core.harbor.attempt_outcome import (
        classify_agent_record,
        classify_verifier_phase,
    )

    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        role,
        tmp_path / "events.jsonl",
    )

    import asyncio
    from types import SimpleNamespace

    commands = []

    async def subprocess(*args, **kwargs):
        commands.append(args)
        output = asyncio.StreamReader()
        failing = args[1:3] == ("buildx", stage)
        output.feed_data(
            (progress if failing else network_command_result(args[1:])).encode()
        )
        output.feed_eof()

        async def wait():
            return (130 if progress else 1) if failing else 0

        return SimpleNamespace(stdout=output, wait=wait, returncode=await wait())

    async def client(*args):
        return {}

    monkeypatch.setattr("ge_core.harbor.image_build.build_client_environment", client)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", subprocess)
    with pytest.raises(RuntimeError) as raised:
        await builder.build(10)
    if stage != "build":
        assert not any(args[1:3] == ("buildx", "build") for args in commands)
    record = {
        "exception_info": {
            "exception_type": type(raised.value).__name__,
            "exception_message": str(raised.value),
        }
    }
    failure = (
        classify_agent_record(record)
        if role == "environment"
        else classify_verifier_phase(record, None)
    )
    assert failure is not None
    assert failure.phase == ("agent" if role == "environment" else "verifier")
    assert failure.retryable is retryable
    assert failure.code == (
        "task_image_build_setup_failed" if retryable else "task_image_build_failed"
    )

    if retryable and stage == "build":
        assert "Docker import" in str(raised.value)
        assert "64 of 128 bytes" in str(raised.value)
        assert sum(args[1:3] == ("buildx", "build") for args in commands) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_failed", [False, True])
async def test_cleanup_does_not_forget_builder_when_absence_is_unproven(
    tmp_path, monkeypatch, lookup_failed
):
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "events.jsonl",
    )
    builder.created = True
    builder.save()

    async def command(*args, **kwargs):
        if args[:2] == ("buildx", "rm") or lookup_failed:
            raise TaskImageBuildError("Docker unavailable")
        return builder.name + "*\n"

    monkeypatch.setattr(builder, "command", command)
    with pytest.raises(TaskImageBuildError, match="cleanup failed"):
        await builder.close()
    assert json.loads(builder.journal.read_text())["created"] is True


@pytest.mark.docker
@pytest.mark.asyncio
async def test_image_only_verifier_is_imported_without_host_pull(tmp_path, monkeypatch):
    root = source_task(tmp_path / "task")
    (root / "tests/Dockerfile").unlink()
    with (root / "task.toml").open("a") as stream:
        stream.write('[verifier.environment]\ndocker_image="alpine:3.22"\n')
    builder = TaskImageBuilder(
        inspect_image_sources(root), "tests", tmp_path / "images.jsonl"
    )
    command = builder.command

    async def forbid_host_pull(*args, **kwargs):
        assert args[0] != "pull", "source image imports must use isolated BuildKit"
        return await command(*args, **kwargs)

    monkeypatch.setattr(builder, "command", forbid_host_pull)
    try:
        images = await builder.build(180)
        assert images["main"].startswith(builder.name + ":")
        assert (
            await builder.command(
                "run", "--rm", images["main"], "cat", "/etc/alpine-release"
            )
        ).startswith("3.22.")
    finally:
        await builder.close()


def test_missing_build_network_fails_before_allocating_resources(tmp_path):
    root = source_task(tmp_path / "task")
    task = root / "task.toml"
    raw = task.read_text()
    start, end = raw.index("[metadata.ge.build_network]"), raw.index("[environment]")
    task.write_text(raw[:start] + raw[end:])
    state = tmp_path / "state"
    with pytest.raises(TaskImageBuildError, match="build_network"):
        TaskImageBuilder(
            inspect_image_sources(root), "environment", tmp_path / "log", state
        )
    assert not state.exists()


async def test_native_no_cache_and_frontend_forward_approved_digest(
    tmp_path, monkeypatch
):
    from test_source_approval import BASE, approve

    root = source_task(tmp_path / "task", approved=False)
    recipe = root / "environment/Dockerfile"
    recipe.write_text("# syntax=docker/dockerfile:1.6\nFROM alpine:3.22\n")
    original = recipe.read_bytes()
    (root / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build:\n      context: .\n      no_cache: true\n"
    )
    frontend = "docker.io/docker/dockerfile@sha256:" + "b" * 64
    mirror = "us-east1-docker.pkg.dev/project/ge/frontend@sha256:" + "b" * 64
    approve(root, {"alpine:3.22": BASE, "docker/dockerfile:1.6": frontend})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": BASE, "docker/dockerfile:1.6": mirror},
    )
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        await builder.build(10)
        call = next(c for c in calls if c[:2] == ("buildx", "build"))
        assert "--no-cache" in call
        assert f"BUILDKIT_SYNTAX={mirror}" in call
        assert "BUILDKIT_SYNTAX=docker/dockerfile:1.6" not in call
        assert f"alpine:3.22=docker-image://{BASE}" in call
        assert recipe.read_bytes() == original
    finally:
        await builder.close()


def _stateless_roots(tmp: Path) -> list[Path]:
    return sorted(tmp.glob("ge-task-build-*"))


@pytest.mark.asyncio
async def test_a_stateless_builder_whose_cleanup_failed_leaves_no_temp_root(
    tmp_path, monkeypatch
):
    """With no state dir nothing can recover the root, so it goes with the builder."""
    import gc
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "events.jsonl",
    )
    builder.created = True

    async def broken(*args, **kwargs):
        raise TaskImageBuildError("Docker unavailable")

    builder.command = broken  # type: ignore[method-assign]
    with pytest.raises(TaskImageBuildError, match="cleanup failed"):
        await builder.close()
    assert _stateless_roots(tmp_path / "tmp")
    del builder
    gc.collect()

    assert _stateless_roots(tmp_path / "tmp") == []


def test_a_builder_that_fails_to_construct_leaves_no_temp_root(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    def full_disk(self):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(TaskImageBuilder, "save", full_disk)
    with pytest.raises(OSError, match="No space"):
        TaskImageBuilder(
            inspect_image_sources(source_task(tmp_path / "task")),
            "environment",
            tmp_path / "events.jsonl",
        )

    assert _stateless_roots(tmp_path / "tmp") == []


def _write_layouts(args):
    """Emulate the OCI layout a build writes when it is asked for one."""
    if args[:2] != ("buildx", "build"):
        return
    for value in args:
        if value.startswith("type=oci,dest="):
            layout = Path(value.split("dest=", 1)[1].split(",", 1)[0])
            layout.mkdir()
            (layout / "index.json").write_text(
                json.dumps({"manifests": [{"digest": "sha256:" + "a" * 64}]})
            )


def _oci_layouts(call):
    """The OCI layout outputs a build command asks for."""
    return [value for value in call if value.startswith("type=oci,dest=")]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["environment", "tests"])
async def test_only_an_image_built_from_is_written_as_a_layout(
    tmp_path, monkeypatch, role
):
    """The task image gets an OCI layout only when the verifier builds FROM it; the
    builder and its layouts are gone before the image is handed to the trial."""
    sources = inspect_image_sources(source_task(tmp_path / "task"))
    builder = TaskImageBuilder(sources, role, tmp_path / "events.jsonl")
    calls = []

    async def command(*args, **kwargs):
        """Record each command and emulate the layouts it asks for."""
        calls.append(args)
        _write_layouts(args)
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        images = await builder.build(10)
        assert builder.release_task is not None
        await builder.release_task
        builds = [call for call in calls if call[:2] == ("buildx", "build")]
        tags = [call[call.index("--tag") + 1] for call in builds]
        if role == "environment":
            assert tags == [builder.name + ":environment-main"]
            assert [_oci_layouts(call) for call in builds] == [[]]
        else:
            assert tags == [
                builder.name + ":environment-main",
                builder.name + ":tests-main",
            ]
            assert [len(_oci_layouts(call)) for call in builds] == [1, 0]
            assert any(
                value.startswith("task-base:1=oci-layout://") for value in builds[1]
            )
        released = calls.index(("buildx", "rm", "--force", builder.name))
        assert released > calls.index(builds[-1])
        assert not builder.created and not builder.network_created
        assert builder.layouts == {}
        assert not (builder.root / "environment-main").exists()
        assert not (builder.root / "tests-main").exists()
        assert images["main"] == tags[-1]
    finally:
        await builder.close()
    assert calls.count(("buildx", "rm", "--force", builder.name)) == 1


@pytest.mark.asyncio
async def test_a_failed_release_is_finished_by_close(tmp_path, monkeypatch):
    """A builder that cannot be removed after the build stays journaled for close."""
    sources = inspect_image_sources(source_task(tmp_path / "task"))
    builder = TaskImageBuilder(sources, "environment", tmp_path / "events.jsonl")
    removals = []

    async def command(*args, **kwargs):
        """Refuse the first builder removal, as a busy daemon would."""
        if args[:2] == ("buildx", "rm"):
            removals.append(args)
            if len(removals) == 1:
                raise TaskImageBuildError("daemon busy")
        _write_layouts(args)
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    await builder.build(10)
    assert builder.release_task is not None
    await builder.release_task
    assert builder.created
    events = [json.loads(line) for line in builder.evidence.read_text().splitlines()]
    assert any(event.get("status") == "release_deferred" for event in events)
    await builder.close()
    assert len(removals) == 2 and not builder.created


def offline_source_task(root):
    """Build both roles from a pinned base with kernel-level offline assertions."""
    source_task(root)
    config = root / "task.toml"
    text = config.read_text()
    start = text.index("[metadata.ge.build_network]")
    end = text.index("[environment]", start)
    config.write_text(
        text[:start] + '[metadata.ge.build_network]\nmode="none"\n' + text[end:]
    )
    for role, base in (("environment", "alpine:3.22"), ("tests", "task-base:1")):
        (root / role / "Dockerfile").write_text(
            f"FROM {base}\n"
            'RUN test -z "$(ip route)" && ! nc -z -w 2 1.1.1.1 443 && '
            'test -z "$HTTP_PROXY$HTTPS_PROXY" && echo offline > /'
            + role
            + "-offline\n"
        )
    return root


@pytest.mark.asyncio
async def test_an_offline_task_builds_once_into_the_daemon_store(tmp_path, monkeypatch):
    """An offline task builds on Docker's own builder: no builder, network or layout
    copy, and the verifier reads its sibling by tag under the source policy."""
    sources = inspect_image_sources(offline_source_task(tmp_path / "task"))
    builder = TaskImageBuilder(sources, "tests", tmp_path / "events.jsonl")
    calls, policies = [], []

    async def command(*args, **kwargs):
        """Record each command and the source policy each build ran under."""
        calls.append(args)
        if args[:2] == ("buildx", "build"):
            policies.append(
                json.loads((builder.root / "source-policy.json").read_text())
            )
        _write_layouts(args)
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        images = await builder.build(10)
        await builder.release_task
        builds = [call for call in calls if call[:2] == ("buildx", "build")]
        assert [call[call.index("--builder") + 1] for call in builds] == [
            "default",
            "default",
        ]
        assert not any(call[:2] == ("buildx", "create") for call in calls)
        assert not any(call[:2] == ("network", "create") for call in calls)
        assert [_oci_layouts(call) for call in builds] == [[], []]
        sibling = f"docker-image://docker.io/library/{builder.name}:environment-main"
        assert f"task-base:1={sibling}" in builds[1]
        allowed = {
            rule["selector"]["identifier"]
            for rule in policies[1]["rules"]
            if rule["action"] == "ALLOW"
        }
        assert sibling in allowed
        assert not any(value.startswith("oci-layout://") for value in allowed)
        assert images["main"] == builder.name + ":tests-main"
    finally:
        await builder.close()


@pytest.mark.asyncio
async def test_an_offline_close_removes_its_tags_and_no_builder(tmp_path, monkeypatch):
    """An offline build has no builder or network to release; close removes its tags."""
    sources = inspect_image_sources(offline_source_task(tmp_path / "task"))
    builder = TaskImageBuilder(sources, "tests", tmp_path / "events.jsonl")
    calls = []

    async def command(*args, **kwargs):
        """Record each command; every built tag is present until removed."""
        calls.append(args)
        if args[:3] == ("image", "ls", "--quiet"):
            return "sha256:" + "a" * 64
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    await builder.build(10)
    tags = sorted(builder.images.values())
    await builder.close()
    assert not any(call[:2] in {("buildx", "rm"), ("network", "rm")} for call in calls)
    assert sorted(call[2] for call in calls if call[:2] == ("image", "rm")) == tags
    assert len(tags) == 2 and builder.images == {}


@pytest.mark.asyncio
async def test_offline_runs_keep_approved_registry_fetches_separate(
    tmp_path, monkeypatch
):
    """Offline instructions do not disable daemon-only immutable base resolution."""
    sources = inspect_image_sources(offline_source_task(tmp_path / "task"))
    builder = TaskImageBuilder(sources, "tests", tmp_path / "events.jsonl")
    calls = []

    async def command(*args, **kwargs):
        """Capture the actual builder contract and emulate its OCI handoff."""
        calls.append(args)
        _write_layouts(args)
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        assert builder.network.policy.mode == "allowlist"
        assert {"registry-1.docker.io"} <= set(builder.network.policy.allowed_hosts)
        assert "pypi.org" not in builder.network.policy.allowed_hosts
        await builder.build(10)
        builds = [call for call in calls if call[:2] == ("buildx", "build")]
        assert len(builds) == 2
        for call in builds:
            assert call[call.index("--network") + 1] == "none"
            assert not any(
                value.startswith("HTTP_PROXY=") or value.startswith("HTTPS_PROXY=")
                for value in call
            )
            assert "--allow" not in call
            assert not any(v.startswith(TOOL_PROXY_ARG) for v in call)
    finally:
        await builder.close()


@pytest.mark.docker
@pytest.mark.asyncio
@pytest.mark.parametrize("remove_offline_option", [False, True])
async def test_real_offline_roles_fetch_pinned_base_and_deny_run_network(
    tmp_path, monkeypatch, remove_offline_option
):
    """The same role recipes pass offline and reject a relaxed execution network."""
    builder = TaskImageBuilder(
        inspect_image_sources(offline_source_task(tmp_path / "task")),
        "tests",
        tmp_path / "build.jsonl",
    )
    original = builder.command

    async def command(*args, **kwargs):
        """Remove only the offline RUN option for the causal negative control."""
        if (
            remove_offline_option
            and args[:2] == ("buildx", "build")
            and "--network" in args
        ):
            options = list(args)
            position = options.index("--network")
            del options[position : position + 2]
            args = tuple(options)
        return await original(*args, **kwargs)

    monkeypatch.setattr(builder, "command", command)
    try:
        if remove_offline_option:
            with pytest.raises(TaskImageBuildError):
                await builder.build(300)
            evidence = builder.evidence.read_text()
            assert "did not complete successfully: exit code: 1" in evidence
            assert "failed to resolve source metadata" not in evidence
        else:
            images = await builder.build(300)
            output = await builder.command(
                "run",
                "--rm",
                "--network",
                "none",
                images["main"],
                "sh",
                "-c",
                "cat /environment-offline /tests-offline",
            )
            assert output == "offline\noffline\n"
            records = [
                json.loads(line) for line in builder.evidence.read_text().splitlines()
            ]
            assert (
                len([record for record in records if record.get("status") == "built"])
                == 2
            )
    finally:
        await builder.close()
    assert not builder.root.exists()


def test_offline_custom_frontend_is_refused_before_resources(tmp_path):
    """An approved frontend cannot choose its own networking in an offline build."""
    root = offline_source_task(tmp_path / "task")
    frontend = "docker.io/docker/dockerfile@sha256:" + "b" * 64
    recipe = root / "environment/Dockerfile"
    recipe.write_text(f"# syntax={frontend}\n" + recipe.read_text())
    with (root / "task.toml").open("a") as stream:
        stream.write(f'"{frontend}" = "{frontend}"\n')
    state = tmp_path / "state"
    with pytest.raises(
        TaskImageBuildError, match="offline builds cannot use external frontends"
    ):
        TaskImageBuilder(
            inspect_image_sources(root), "environment", tmp_path / "events", state
        )
    assert not state.exists()


@pytest.mark.asyncio
async def test_declared_allowlist_keeps_existing_run_proxy(tmp_path, monkeypatch):
    """The registry-only offline policy does not alter admitted online recipes."""
    builder = TaskImageBuilder(
        inspect_image_sources(source_task(tmp_path / "task")),
        "environment",
        tmp_path / "events",
    )
    calls = []

    async def command(*args, **kwargs):
        """Capture the existing allowed-download build arguments."""
        calls.append(args)
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        await builder.build(10)
        build = next(call for call in calls if call[:2] == ("buildx", "build"))
        assert "--network" not in build
        assert any(value.startswith("HTTP_PROXY=http://") for value in build)
        assert {"dl-cdn.alpinelinux.org"} <= set(builder.network.policy.allowed_hosts)
    finally:
        await builder.close()


@pytest.mark.asyncio
async def test_an_allowlist_without_registry_hosts_still_fetches_approved_bases(
    tmp_path,
):
    """Approved bases need no listing, and their hosts stay off the RUN steps' port."""
    root = source_task(tmp_path / "task")
    toml = (root / "task.toml").read_text()
    start = toml.index("allowed_hosts=[")
    end = toml.index("]\n", start) + 2
    (root / "task.toml").write_text(
        toml[:start] + 'allowed_hosts=["dl-cdn.alpinelinux.org"]\n' + toml[end:]
    )
    builder = TaskImageBuilder(
        inspect_image_sources(root), "environment", tmp_path / "events"
    )
    try:
        assert builder.network.policy == BuildNetworkPolicy(
            "allowlist",
            (
                "auth.docker.io",
                "dl-cdn.alpinelinux.org",
                "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
                "production.cloudflare.docker.com",
                "production.cloudfront.docker.com",
                "registry-1.docker.io",
            ),
        )
        assert builder.network.run_policy == BuildNetworkPolicy(
            "allowlist", ("dl-cdn.alpinelinux.org",)
        )
    finally:
        await builder.close()


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker compose")
@pytest.mark.asyncio
async def test_overlay_gives_a_build_and_image_service_the_built_image_and_never_pulls(
    tmp_path, monkeypatch
):
    """The compose merge the run performs leaves the service built and never pulled."""
    from harbor.environments.docker.docker import DockerEnvironment
    from harbor.models.task.config import EnvironmentConfig
    from harbor.models.trial.paths import TrialPaths

    from ge_core.harbor.source_environment import SourceDockerEnvironment

    root = source_task(tmp_path / "task")
    compose = root / "environment" / "docker-compose.yaml"
    compose.write_text(
        "services:\n  main:\n    pull_policy: build\n"
        "  app:\n    build: {context: .}\n    image: app-img:1\n"
        "    pull_policy: always\n    command: [sleep, infinity]\n"
    )
    paths = TrialPaths(tmp_path / "trial")
    paths.trial_dir.mkdir()
    env = SourceDockerEnvironment(
        environment_dir=root / "environment",
        environment_name="overlay-merge",
        session_id="overlay-" + tmp_path.name,
        trial_paths=paths,
        task_env_config=EnvironmentConfig(build_timeout_sec=300),
    )

    async def command(self, *args, **kwargs):
        """Answers the builder's docker commands without a daemon."""
        return network_command_result(args)

    async def build_recipe(self, recipe, timeout):
        """Records a tag per recipe instead of building."""
        self.images[recipe.key] = f"built/{recipe.service}:1"

    async def started(self, force_build):
        """Skips `docker compose up`; only the overlay is under test."""
        return None

    monkeypatch.setattr(TaskImageBuilder, "command", command)
    monkeypatch.setattr(TaskImageBuilder, "build_recipe", build_recipe)
    monkeypatch.setattr(DockerEnvironment, "start", started)
    try:
        await env.start(False)
        merged = subprocess.run(
            ["docker", "compose", "-f", str(compose)]
            + ["-f", str(env._source_overlay), "config", "--format", "json"],
            capture_output=True,
            text=True,
        )
    finally:
        await env._source_builder.close()
    assert merged.returncode == 0, merged.stderr
    app = json.loads(merged.stdout)["services"]["app"]
    assert app["image"] == "built/app:1"
    assert app["pull_policy"] == "never"
    assert "build" not in app


@pytest.mark.asyncio
async def test_build_pull_candidate_survives_tail_trim(tmp_path, monkeypatch):
    """Keep split statuses from before the retained tail, even on failure."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from ge_core.harbor import image_build

    root = source_task(tmp_path / "task")
    (root / "environment" / "Dockerfile").write_text(
        "FROM --platform=linux/arm64 alpine:3.22 AS tools\n"
    )
    sources = inspect_image_sources(root)
    builder = TaskImageBuilder(sources, "environment", tmp_path / "events.jsonl")
    ref = builder.registry_images["alpine:3.22"]
    digest = "sha256:" + "d" * 64
    header = f"#6 [context alpine:3.22] {ref}\n"
    done = f"#6 {digest} 11.80MB / 11.80MB 0.9s done\n"
    progress = (
        f"#6 {digest} 0B / 11.80MB 0.2s\n"
        f"#6 {digest} 2.10MB / 11.80MB 0.5s\n"
        f"#6 {digest} 11.80MB / 11.80MB 0.8s\n"
        f"{done}{done}#6 extracting {digest} 1.1s done\n#6 DONE 2.0s\n"
    )
    tail = b"#7 0.1 " + b"x" * 1016 + b"\n"
    chunks = [
        header[:12].encode(),
        (header[12:] + progress[:22]).encode(),
        progress[22:].encode(),
        *([tail * 64] * 17),
        b"",
    ]
    process = Mock(returncode=1, wait=AsyncMock(return_value=1))
    process.stdout.read = AsyncMock(side_effect=chunks)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    monkeypatch.setattr(
        image_build, "build_client_environment", AsyncMock(return_value={})
    )
    monkeypatch.setattr(image_build, "host_platform", lambda: "linux/amd64")
    recipe = sources.ordered("environment")[0]
    with pytest.raises(TaskImageBuildError, match="exit 1"):
        await builder.build_recipe(recipe, 10)
    events = [json.loads(line) for line in builder.evidence.read_text().splitlines()]
    assert events[-1]["status"] == "failed"
    command = events[-2]
    assert command["output"] == tail.decode() * 1024
    assert command["builder"] == builder.name
    assert command["recipe"] == "environment/main"
    assert command["pull_candidates"] == [
        {
            "step": "6",
            "digest": digest,
            "source": "remote",
            "reference": ref,
            "platform": "linux/arm64",
            "observations": ["zero", "ingest", "commit"],
            "delivery": "unknown",
        }
    ]


_BASE = "us-east1-docker.pkg.dev/project/repo/base@sha256:" + "1" * 64
_OTHER = "us-east1-docker.pkg.dev/project/repo/other@sha256:" + "2" * 64
_SYNTAX = "docker.io/docker/dockerfile@sha256:" + "3" * 64
_LAYER = "sha256:" + "d" * 64


def _pull_tracker(tmp_path, *, builder_platform="linux/amd64", stages=None):
    """Make a tracker with two registry pins and a local sibling."""
    from ge_core.harbor.image_build import _BuildPullTracker
    from ge_core.harbor.image_sources import ImageRecipe

    recipe = ImageRecipe(
        key="environment/main",
        role="environment",
        service="main",
        context=tmp_path,
        dockerfile=tmp_path / "Dockerfile",
        alias=None,
        dependencies=("tools", "other", "base"),
        frontend="syntax",
        platform="linux/arm64",
    )
    return _BuildPullTracker(
        recipe,
        {"tools": _BASE, "other": _OTHER, "syntax": _SYNTAX},
        {"base"},
        builder_platform,
        stages
        if stages is not None
        else [
            (0, "native", "tools", "linux/amd64"),
            (1, "cross", "tools", "linux/arm64"),
            (2, "last", "other", None),
            (3, None, "base", None),
        ],
    )


@pytest.mark.parametrize(
    ("header", "reference", "platform"),
    [
        (f"[native 1/3] FROM {_BASE}", _BASE, "linux/amd64"),
        (f"[linux/arm64 cross 1/3] FROM {_BASE}", _BASE, "linux/arm64"),
        (f"[linux/amd64 cross 1/3] FROM {_BASE}", None, None),
        (f"[cross 1/3] FROM {_OTHER}", None, None),
        (f"[context tools] {_BASE}", _BASE, None),
        (f"[context tools] docker-image://{_BASE}", _BASE, None),
        (f"[context other] {_OTHER}", _OTHER, None),
        (f"[context tools] {_OTHER}", None, None),
        (f"[context base] {_BASE}", None, None),
        (f"[context tools] {_BASE.replace('/base@', '/unexpected@')}", None, None),
        (f"[context tools] {_BASE.replace('/base@', '/base:v1@')}", _BASE, None),
        (f"resolve image config for {_SYNTAX}", _SYNTAX, "linux/amd64"),
        (f"docker-image://{_SYNTAX}", _SYNTAX, "linux/amd64"),
        (f"docker-image://{_BASE}", None, None),
        (f"[internal] load metadata for {_BASE}", None, None),
    ],
)
def test_pull_header_preserves_uncertainty(tmp_path, header, reference, platform):
    """A platform or registry hint needs an unambiguous, consistent binding."""
    tracker = _pull_tracker(tmp_path)
    tracker.feed(f"#6 {header}\n#6 {_LAYER} 107B / 107B 0.1s done\n".encode())
    (row,) = tracker.candidates()
    assert row["reference"] == reference
    assert row["platform"] == platform
    assert row["source"] == ("remote" if reference else "unknown")
    assert row["observations"] == ["commit"]
    assert row["delivery"] == "unknown"


@pytest.mark.parametrize(
    ("second", "platform", "prefix", "reference"),
    [
        ("tools", "linux/arm64", "", None),
        ("tools", "linux/amd64", "", None),
        ("tools", "linux/arm64", "linux/arm64 ", _BASE),
        ("other", "linux/arm64", "", _OTHER),
    ],
)
def test_unlabeled_from_needs_one_matching_unnamed_stage(
    tmp_path, second, platform, prefix, reference
):
    """An instruction number cannot identify a stage, even for identical pins."""
    from ge_core.harbor.image_sources import dockerfile_stage_platforms

    stages = dockerfile_stage_platforms(
        f"FROM --platform=linux/amd64 tools\nFROM --platform={platform} {second}\n"
    )
    tracker = _pull_tracker(tmp_path, stages=stages)
    pin = _OTHER if second == "other" else _BASE
    tracker.feed(
        (
            f"#5 [{prefix}1/3] FROM {pin}\n#5 {_LAYER} 107B / 107B 0.1s done\n"
            f"#6 [stage-1 1/3] FROM {pin}\n#6 {_LAYER} 107B / 107B 0.1s done\n"
        ).encode()
    )
    bare, labeled = tracker.candidates()
    assert bare["reference"] == reference
    assert bare["source"] == ("remote" if reference else "unknown")
    assert bare["platform"] == (platform if reference else None)
    assert (labeled["reference"], labeled["platform"]) == (pin, platform)
    assert bare["delivery"] == labeled["delivery"] == "unknown"


def test_stage_zero_alias_is_not_an_unnamed_stage(tmp_path):
    """A literal AS stage-0 alias must not match a header with no stage label."""
    tracker = _pull_tracker(tmp_path, stages=[(0, "stage-0", "tools", "linux/amd64")])
    tracker.feed(f"#5 [1/3] FROM {_BASE}\n#5 {_LAYER} 107B / 107B 0.1s done\n".encode())
    (row,) = tracker.candidates()
    assert row["source"] == row["delivery"] == "unknown"
    assert row["reference"] is row["platform"] is None


def test_pull_steps_keep_competing_suppliers_and_local_imports(tmp_path):
    """Keep same-region and OCI competitors on the same digest across commands."""
    tracker = _pull_tracker(tmp_path)
    tracker.feed(
        (
            f"#5 [native 1/3] FROM {_BASE}\n"
            f"#6 [context other] {_OTHER}\n"
            f"#5 {_LAYER} 2.10MB / 11.80MB 0.5s\n"
            f"#6 {_LAYER} 11.80MB / 11.80MB 0.8s\n"
            f"#5 {_LAYER} 11.80MB / 11.80MB 0.9s done\n"
            "#6 CANCELED\n"
            "#7 [context base] OCI load from client\n"
            f"#7 [internal] load metadata for {_BASE}\n"
            f"#7 {_LAYER} 0B / 11.80MB 0.1s\n"
            f"#7 {_LAYER} 11.80MB / 11.80MB 0.8s done\n"
        ).encode()
    )
    rows = tracker.candidates()
    assert [
        (r["step"], r["source"], r["reference"], r["observations"]) for r in rows
    ] == [
        ("5", "remote", _BASE, ["ingest", "commit"]),
        ("6", "remote", _OTHER, ["ingest"]),
        ("7", "local_oci", None, ["zero", "commit"]),
    ]
    assert all(r["digest"] == _LAYER and r["delivery"] == "unknown" for r in rows)
    second = _pull_tracker(tmp_path)
    second.feed(f"#5 {_LAYER} 11.80MB / 11.80MB 1.0s done\n".encode())
    (later,) = second.candidates()
    assert later["source"] == "unknown"
    assert later["observations"] == ["commit"]


def test_pull_status_ignores_non_ingest_output(tmp_path):
    """Cache, extraction, echoes, truncated lines and malformed IDs prove no ingest."""
    tracker = _pull_tracker(tmp_path)
    tracker.feed(
        (
            f"#1 [native 1/3] FROM {_BASE}\n#1 CACHED\n"
            f"#1 extracting {_LAYER} 1.1s done\n#1 DONE 2.0s\n"
            f"#2 0.1 #1 {_LAYER} 107B / 107B 0.2s done\n"
            f"#3 {_LAYER[:19]} 107B / 107B 0.2s done\n"
            f"#4 {_LAYER} 1.23MiB / 1.23MiB 0.1s done\n"
            f"#5 {_LAYER} 1.23GB / 1.23GB 0.1s done extra\n"
            f"#6 {_LAYER} 0B / 11.80MB 0."
        ).encode()
    )
    assert tracker.candidates() == []


def test_pull_candidate_cannot_prove_prefix_or_route(tmp_path):
    """The same text can describe a resumed prefix or an alternate URL delivery."""
    tracker = _pull_tracker(tmp_path)
    tracker.feed(
        (
            f"#6 [native 1/3] FROM {_BASE}\n"
            f"#6 {_LAYER} 2.10MB / 11.80MB 0.5s\n"
            f"#6 {_LAYER} 11.80MB / 11.80MB 0.9s done\n"
            "#6 DONE 1.0s\n"
        ).encode()
    )
    (row,) = tracker.candidates()
    assert row["reference"] == _BASE
    assert row["observations"] == ["ingest", "commit"]
    assert row["delivery"] == "unknown"
    assert "bytes" not in row


def test_pull_conflicting_header_and_unknown_host(tmp_path):
    """Withhold a disputed source and avoid using the target for the frontend."""
    tracker = _pull_tracker(tmp_path, builder_platform=None)
    tracker.feed(
        (
            f"#6 [native 1/3] FROM {_BASE}\n"
            f"#6 {_LAYER} 0B / 107B 0.1s\n"
            f"#6 [context other] {_OTHER}\n"
            f"#6 {_LAYER} 107B / 107B 0.2s done\n"
            f"#7 docker-image://{_SYNTAX}\n"
            f"#7 {_LAYER} 107B / 107B 0.3s done\n"
        ).encode()
    )
    disputed, frontend = tracker.candidates()
    assert disputed["source"] == "unknown"
    assert disputed["reference"] is None
    assert frontend["reference"] == _SYNTAX
    assert frontend["platform"] is None


def test_pull_tracker_reassembles_fragments_after_run_output(tmp_path):
    """Skip a RUN continuation that resembles a header, then join bytewise status."""
    tracker = _pull_tracker(tmp_path)
    tracker.feed(b"#4 0.3 some output")
    tracker.feed(f"#6 [context other] {_OTHER}\n".encode())
    for byte in (
        f"#6 [native 1/3] FROM {_BASE}\r\n"
        f"#6 {_LAYER} 1.23kB / 50.00MB 0.1s\r\n"
        f"#6 {_LAYER} 50.00MB / 50.00MB 0.2s done\r\n"
    ).encode():
        tracker.feed(bytes([byte]))
    (row,) = tracker.candidates()
    assert row["reference"] == _BASE
    assert row["observations"] == ["ingest", "commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("parse_error", [False, True])
async def test_build_pull_hints_do_not_change_execution(
    tmp_path, monkeypatch, parse_error
):
    """Keep explicit targets independent of host probes and optional stage hints."""
    import asyncio
    from dataclasses import replace
    from unittest.mock import AsyncMock, Mock

    from ge_core.harbor import image_build
    from ge_core.harbor.image_sources import ImageReferenceBudgetError

    root = source_task(tmp_path / "task")
    (root / "environment" / "Dockerfile").write_text(
        "ARG BASE=alpine:3.22\nFROM --platform=$TARGETPLATFORM $BASE AS cross\n"
    )
    sources = inspect_image_sources(root)
    builder = TaskImageBuilder(sources, "environment", tmp_path / "events.jsonl")
    ref = builder.registry_images["alpine:3.22"]
    recipe = replace(sources.ordered("environment")[0], platform="linux/arm64")
    header = f"#1 [cross 1/3] FROM {ref}\n"
    status = f"#1 {_LAYER} 0B / 11.80MB 0.1s\n"
    build = Mock(returncode=0, wait=AsyncMock(return_value=0))
    build.stdout.read = AsyncMock(side_effect=[(header + status).encode(), b""])
    inspect = Mock(returncode=0, wait=AsyncMock(return_value=0))
    inspect.stdout.read = AsyncMock(side_effect=[b"sha256:abc\n", b""])
    spawn = AsyncMock(side_effect=[build, inspect])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        image_build, "build_client_environment", AsyncMock(return_value={})
    )
    monkeypatch.setattr(image_build, "host_platform", Mock(side_effect=AssertionError))
    if parse_error:
        monkeypatch.setattr(
            image_build,
            "dockerfile_stage_platforms",
            Mock(side_effect=ImageReferenceBudgetError),
        )
    await builder.build_recipe(recipe, 10)
    assert spawn.await_count == 2
    events = [json.loads(line) for line in builder.evidence.read_text().splitlines()]
    command, inspect_row, result = events[-3:]
    assert command["output"] == header + status
    (row,) = command["pull_candidates"]
    assert row["reference"] == (None if parse_error else ref)
    assert row["platform"] == (None if parse_error else "linux/arm64")
    assert row["delivery"] == "unknown"
    assert "pull_candidates" not in inspect_row
    assert result["status"] == "built"
    assert result["image_id"] == "sha256:abc"
