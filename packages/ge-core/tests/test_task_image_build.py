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


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["environment", "tests"])
@pytest.mark.parametrize("stage", ["create", "inspect", "build"])
async def test_builder_stage_failure_has_correct_retry_disposition(
    tmp_path, monkeypatch, role, stage
):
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
        output.feed_data(network_command_result(args[1:]).encode())
        output.feed_eof()

        async def wait():
            return 1 if args[1:3] == ("buildx", stage) else 0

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
    assert failure.retryable is (stage != "build")
    assert failure.code == (
        "task_image_build_setup_failed"
        if stage != "build"
        else "task_image_build_failed"
    )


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
        if args[:2] == ("buildx", "build"):
            output = next(value for value in args if value.startswith("type=oci,dest="))
            layout = Path(output.split("dest=", 1)[1].split(",", 1)[0])
            layout.mkdir()
            (layout / "index.json").write_text(
                json.dumps({"manifests": [{"digest": "sha256:" + "a" * 64}]})
            )
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        assert builder.network.policy.mode == "allowlist"
        assert "registry-1.docker.io" in builder.network.policy.allowed_hosts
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
        assert "dl-cdn.alpinelinux.org" in builder.network.policy.allowed_hosts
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
async def test_buildx_command_records_pulled_refs_before_1mib_tail_trim(
    tmp_path, monkeypatch
):
    """Streaming scan retains FROM + COPY --from pulled_refs past >1 MiB stdout,
    ignores RUN echoes and verifier-only deps, and tracks cancelled partial bytes."""
    import asyncio

    from ge_core.harbor import image_build

    base_ref = "us-west1-docker.pkg.dev/p/ge-source-mirror/ubuntu@sha256:" + "a" * 64
    copy_ref = "europe-west1-docker.pkg.dev/p/ge-source-mirror/tools@sha256:" + "b" * 64
    verifier_ref = "us-east1-docker.pkg.dev/p/ge-source-mirror/ver@sha256:" + "d" * 64
    layer_a = "sha256:" + "1" * 64
    layer_b = "sha256:" + "2" * 64

    root = tmp_path / "task"
    (root / "environment").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "task.toml").write_text(
        "[verifier]\n"
        'environment_mode = "separate"\n\n'
        "[metadata.ge]\n"
        'image_policy = "on_demand"\n\n'
        "[metadata.ge.build_network]\n"
        'mode = "none"\n\n'
        "[metadata.ge.source_images]\n"
        f'"ubuntu:22.04" = "{base_ref}"\n'
        f'"tools:1" = "{copy_ref}"\n'
        f'"ver:1" = "{verifier_ref}"\n'
    )
    (root / "environment" / "Dockerfile").write_text(
        "FROM ubuntu:22.04\nCOPY --from=tools:1 /x /x\n"
    )
    (root / "tests" / "Dockerfile").write_text("FROM ver:1\n")
    evidence = tmp_path / "image-build-environment.jsonl"
    builder = TaskImageBuilder(inspect_image_sources(root), "environment", evidence)
    assert set(builder._active_role_registry_images().values()) == {base_ref, copy_ref}

    class _FakeStdout:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        async def read(self, _n: int) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    class _FakeProc:
        def __init__(self, chunks: list[bytes], returncode: int = 0) -> None:
            self.pid = 999_999
            self.stdout = _FakeStdout(chunks)
            self.returncode = returncode

        async def wait(self) -> int:
            return self.returncode

    async def fake_build_env(_root, _hosts):
        return {}

    monkeypatch.setattr(image_build, "build_client_environment", fake_build_env)
    monkeypatch.setattr(image_build, "refresh_channel_registry_auth", lambda *a: None)

    async def fake_gcp_auth(*_a):
        return None

    monkeypatch.setattr(image_build, "refresh_gcp_registry_auth", fake_gcp_auth)

    # 1. Pulls FROM + COPY --from context tools:1, then emits >1.2 MiB output.
    header = (
        f"#4 [internal] load metadata for {base_ref}\n"
        f"#5 [1/3] FROM {base_ref}\n"
        f"#5 {layer_a} 50.0MB / 50.0MB 0.3s done\n"
        "#5 DONE 0.5s\n"
        f"#6 [context tools:1] docker-image://{copy_ref}\n"
        f"#6 extracting {layer_b} 0.2s done\n"
        "#6 DONE 0.4s\n"
    ).encode()
    noisy_tail = (b"#7 0.1 " + b"x" * 1000 + b"\n") * 1300
    partial_out = (
        f"#5 [1/3] FROM {base_ref}\n#5 {layer_a} 1.00MB / 1.00GB 0.2s\n"
    ).encode()
    # 4. RUN step echoes verifier + same-role digests and finishes DONE with no fetch;
    #    plus a cached FROM with no layer transfer -> must record pulled_refs == [].
    spoofed_run = (
        f"#7 [2/3] RUN echo {verifier_ref} {base_ref}\n"
        f"#7 0.1 {verifier_ref}\n"
        f"#7 0.1 {base_ref}\n"
        f"#7 0.2 [1/3] FROM {base_ref}\n"
        "#7 DONE 0.3s\n"
        f"#8 [1/3] FROM {base_ref}\n"
        "#8 DONE 0.1s\n"
    ).encode()
    procs = [
        # Split header right across chunk boundary to prove line buffering works.
        _FakeProc([header[:40], header[40:], noisy_tail], returncode=0),
        # 2. Aborted build after metadata load only (no layer pull).
        _FakeProc(
            [f"#4 [internal] load metadata for {base_ref}\n".encode()],
            returncode=1,
        ),
        # 3. Cancelled mid-pull after 1 MB of a 1 GB layer (no DONE).
        _FakeProc([partial_out], returncode=1),
        # 4. Spoofed RUN echoes + zero-transfer FROM DONE -> pulled_refs == [].
        _FakeProc([spoofed_run], returncode=0),
    ]

    async def fake_exec(*_args, **_kwargs):
        return procs.pop(0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    try:
        await builder.command(
            "buildx",
            "build",
            "--builder",
            builder.name,
            "--platform",
            "linux/arm64",
            ".",
        )
        with pytest.raises(TaskImageBuildError):
            await builder.command("buildx", "build", "--builder", builder.name, ".")
        with pytest.raises(TaskImageBuildError):
            await builder.command("buildx", "build", "--builder", builder.name, ".")
        await builder.command("buildx", "build", "--builder", builder.name, ".")
    finally:
        await builder.close()

    events = [json.loads(line) for line in evidence.read_text().splitlines()]
    build_events = [
        e for e in events if e.get("command", [])[:2] == ["buildx", "build"]
    ]
    assert len(build_events) == 4
    # First build evicted pull lines (>1 MiB), yet kept pulled_refs + platform.
    assert base_ref not in build_events[0]["output"]
    assert copy_ref not in build_events[0]["output"]
    assert build_events[0]["pulled_refs"] == [base_ref, copy_ref]
    assert build_events[0]["platform"] == "linux/arm64"
    assert "partial_pull_bytes" not in build_events[0]
    # Second build aborted before pulling any layers -> empty pulled_refs.
    assert build_events[1]["pulled_refs"] == []
    assert build_events[1]["platform"] == image_build.host_platform()
    assert "partial_pull_bytes" not in build_events[1]
    # Third build cancelled after 1 MB partial progress -> partial_pull_bytes only.
    assert build_events[2]["pulled_refs"] == []
    assert build_events[2]["partial_pull_bytes"] == {base_ref: 1_000_000}
    # Fourth build: RUN echoes of verifier/same-role digests + zero-transfer DONE -> [].
    assert build_events[3]["pulled_refs"] == []
    assert "partial_pull_bytes" not in build_events[3]

    # Mirror pair sharing one digest: west-only fetch matches ONLY west, not east.
    shared_digest = "sha256:" + "e" * 64
    east_mirror = f"us-east1-docker.pkg.dev/p/ge/img@{shared_digest}"
    west_mirror = f"us-west1-docker.pkg.dev/p/ge/img@{shared_digest}"
    tracker = image_build._BuildPullTracker(
        {"east:1": east_mirror, "west:1": west_mirror}
    )
    tracker.feed(
        (
            f"#5 [1/2] FROM {west_mirror}\n"
            f"#5 {layer_a} 10.0MB / 10.0MB 0.2s done\n"
            "#5 DONE 0.3s\n"
        ).encode()
    )
    assert tracker.finish() == ([west_mirror], {})

    # Per-stage `FROM --platform=linux/arm64` inside a `linux/amd64` build preserves
    # arm64 for that ref while other refs stay linux/amd64.
    arm_ref = "us-west1-docker.pkg.dev/p/ge/arm-tool@sha256:" + "f" * 64
    amd_ref = "us-west1-docker.pkg.dev/p/ge/amd-base@sha256:" + "9" * 64
    stage_df = tmp_path / "stage.Dockerfile"
    stage_df.write_text(
        f"FROM --platform=linux/arm64 {arm_ref} AS helper\nFROM {amd_ref}\n"
    )
    reg_map = {"arm:1": arm_ref, "amd:1": amd_ref}
    declared = image_build._dockerfile_ref_platforms(stage_df, reg_map)
    assert declared == {arm_ref: ["linux/arm64"]}
    stage_tracker = image_build._BuildPullTracker(
        reg_map, default_platform="linux/amd64", ref_platforms=declared
    )
    stage_tracker.feed(
        (
            f"#5 [linux/arm64 helper 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 90.0MB / 90.0MB 0.3s done\n"
            "#5 DONE 0.4s\n"
            f"#6 [stage-1 1/1] FROM {amd_ref}\n"
            f"#6 {layer_b} 10.0MB / 10.0MB 0.1s done\n"
            "#6 DONE 0.2s\n"
        ).encode()
    )
    assert stage_tracker.finish() == ([arm_ref, amd_ref], {})
    assert stage_tracker.finish_platforms() == {
        arm_ref: ["linux/arm64"],
        amd_ref: ["linux/amd64"],
    }

    # Same digest index pulled for BOTH amd64 and arm64 preserves BOTH platforms.
    both_df = tmp_path / "both.Dockerfile"
    both_df.write_text(
        f"FROM --platform=linux/amd64 {arm_ref} AS a\n"
        f"FROM --platform=linux/arm64 {arm_ref} AS b\n"
    )
    assert image_build._dockerfile_ref_platforms(both_df, {"m:1": arm_ref}) == {
        arm_ref: ["linux/amd64", "linux/arm64"]
    }
    dual_tracker = image_build._BuildPullTracker(
        {"m:1": arm_ref}, default_platform="linux/amd64"
    )
    dual_tracker.feed(
        (
            f"#5 [linux/amd64 a 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 100.0MB / 100.0MB 0.2s done\n"
            "#5 DONE 0.3s\n"
            f"#6 [linux/arm64 b 1/1] FROM {arm_ref}\n"
            f"#6 {layer_b} 900.0MB / 900.0MB 0.5s done\n"
            "#6 DONE 0.6s\n"
        ).encode()
    )
    assert dual_tracker.finish() == ([arm_ref], {})
    assert dual_tracker.finish_platforms() == {arm_ref: ["linux/amd64", "linux/arm64"]}

    # Completing linux/amd64 on a multi-platform digest must NOT drop partial
    # pull bytes recorded on an incomplete linux/arm64 step of the same digest.
    partial_plat_tracker = image_build._BuildPullTracker(
        {"dual:1": arm_ref},
        default_platform="linux/amd64",
        ref_platforms={arm_ref: ["linux/amd64", "linux/arm64"]},
    )
    partial_plat_tracker.feed(
        (
            f"#5 [linux/amd64 a 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 10.0MB / 10.0MB 0.1s done\n"
            "#5 DONE 0.2s\n"
            f"#6 [linux/arm64 b 1/1] FROM {arm_ref}\n"
            f"#6 {layer_b} 500.0MB / 900.0MB 2.0s\n"
        ).encode()
    )
    assert partial_plat_tracker.finish_platforms() == {arm_ref: ["linux/amd64"]}
    assert partial_plat_tracker.finish_partial_by_platform() == {
        arm_ref: {"linux/arm64": 500_000_000}
    }
    assert partial_plat_tracker.finish() == ([arm_ref], {arm_ref: 500_000_000})

    # Multi-stage Dockerfile with two `FROM --platform=...` on one ref where only
    # `[active 1/1]` executes must attribute ONLY `active`'s platform, never the
    # unused stage's platform.
    multi_stage_df = tmp_path / "unused-stage.Dockerfile"
    multi_stage_df.write_text(
        f"FROM --platform=linux/arm64 {arm_ref} AS unused_arm\n"
        f"FROM --platform=linux/amd64 {arm_ref} AS active\n"
    )
    stage_map = image_build._dockerfile_stage_platforms(
        multi_stage_df, {"dual:1": arm_ref}
    )
    assert stage_map[("unused_arm", arm_ref)] == "linux/arm64"
    assert stage_map[("active", arm_ref)] == "linux/amd64"
    active_only = image_build._BuildPullTracker(
        {"dual:1": arm_ref},
        default_platform="linux/amd64",
        ref_platforms=image_build._dockerfile_ref_platforms(
            multi_stage_df, {"dual:1": arm_ref}
        ),
        stage_platforms=stage_map,
    )
    active_only.feed(
        (
            f"#5 [active 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 10.0MB / 10.0MB 0.1s done\n"
            "#5 DONE 0.2s\n"
        ).encode()
    )
    assert active_only.finish_platforms() == {arm_ref: ["linux/amd64"]}

    # Conversely, completing only `[unused_arm 1/1]` attributes ONLY `linux/arm64`.
    arm_only = image_build._BuildPullTracker(
        {"dual:1": arm_ref},
        default_platform="linux/amd64",
        ref_platforms=image_build._dockerfile_ref_platforms(
            multi_stage_df, {"dual:1": arm_ref}
        ),
        stage_platforms=stage_map,
    )
    arm_only.feed(
        (
            f"#5 [unused_arm 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 10.0MB / 10.0MB 0.1s done\n"
            "#5 DONE 0.2s\n"
        ).encode()
    )
    assert arm_only.finish_platforms() == {arm_ref: ["linux/arm64"]}

    # Also when the active stage omits `--platform=` while an unused stage sets
    # `linux/arm64`, `[active 1/1]` inherits default_platform (`linux/amd64`).
    implicit_df = tmp_path / "implicit-active.Dockerfile"
    implicit_df.write_text(
        f"FROM --platform=linux/arm64 {arm_ref} AS unused_arm\n"
        f"FROM {arm_ref} AS active\n"
    )
    implicit_tracker = image_build._BuildPullTracker(
        {"dual:1": arm_ref},
        default_platform="linux/amd64",
        ref_platforms=image_build._dockerfile_ref_platforms(
            implicit_df, {"dual:1": arm_ref}
        ),
        stage_platforms=image_build._dockerfile_stage_platforms(
            implicit_df, {"dual:1": arm_ref}
        ),
    )
    implicit_tracker.feed(
        (
            f"#5 [active 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 10.0MB / 10.0MB 0.1s done\n"
            "#5 DONE 0.2s\n"
        ).encode()
    )
    assert implicit_tracker.finish_platforms() == {arm_ref: ["linux/amd64"]}

    # Even without stage_platforms, multiple declared ref_platforms never expand
    # one platformless step into all declared platforms.
    no_stage_tracker = image_build._BuildPullTracker(
        {"dual:1": arm_ref},
        default_platform="linux/amd64",
        ref_platforms={arm_ref: ["linux/amd64", "linux/arm64"]},
    )
    no_stage_tracker.feed(
        (
            f"#5 [active 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 10.0MB / 10.0MB 0.1s done\n"
            "#5 DONE 0.2s\n"
        ).encode()
    )
    assert no_stage_tracker.finish_platforms() == {arm_ref: ["linux/amd64"]}

    # ARG-based FROM ref (both Dockerfile default and recipe build_args override)
    # resolves before matching stage platforms.
    arg_df = tmp_path / "arg-from.Dockerfile"
    arg_df.write_text(
        f"ARG BASE={arm_ref}\n"
        "ARG PLAT=linux/arm64\n"
        "FROM --platform=${PLAT} ${BASE} AS active\n"
    )
    arg_stages = image_build._dockerfile_stage_platforms(arg_df, {"base:1": arm_ref})
    assert arg_stages[("active", arm_ref)] == "linux/arm64"
    arg_tracker = image_build._BuildPullTracker(
        {"base:1": arm_ref},
        default_platform="linux/amd64",
        stage_platforms=arg_stages,
    )
    arg_tracker.feed(
        (
            f"#5 [active 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 10.0MB / 10.0MB 0.1s done\n"
            "#5 DONE 0.2s\n"
        ).encode()
    )
    assert arg_tracker.finish_platforms() == {arm_ref: ["linux/arm64"]}
    override_df = tmp_path / "arg-override.Dockerfile"
    override_df.write_text(
        "ARG BASE=placeholder:1\nFROM --platform=linux/arm64 ${BASE} AS active\n"
    )
    override_stages = image_build._dockerfile_stage_platforms(
        override_df,
        {"base:1": arm_ref},
        build_args={"BASE": arm_ref},
    )
    assert override_stages[("active", arm_ref)] == "linux/arm64"

    # Explicit alias `AS stage-1` on stage 0 is NEVER overwritten by generated
    # key `stage-1` on stage 1.
    alias_collision_df = tmp_path / "stage-alias-collision.Dockerfile"
    alias_collision_df.write_text(
        f"FROM --platform=linux/arm64 {arm_ref} AS stage-1\nFROM {arm_ref} AS final\n"
    )
    coll_stages = image_build._dockerfile_stage_platforms(
        alias_collision_df, {"base:1": arm_ref}
    )
    assert coll_stages[("stage-1", arm_ref)] == "linux/arm64"
    assert coll_stages[("final", arm_ref)] is None

    # Two unfinished steps on the same platform sharing a blob retain the largest
    # observation (5 MB) regardless of step order.
    for first_mb, second_mb in (("1.0MB", "5.0MB"), ("5.0MB", "1.0MB")):
        shared_partial = image_build._BuildPullTracker(
            {"a:1": arm_ref, "b:1": amd_ref}, default_platform="linux/amd64"
        )
        shared_partial.feed(
            (
                f"#5 [a 1/1] FROM {arm_ref}\n"
                f"#5 {layer_a} {first_mb} / 10.0MB 0.2s\n"
                f"#6 [b 1/1] FROM {amd_ref}\n"
                f"#6 {layer_a} {second_mb} / 10.0MB 0.5s\n"
            ).encode()
        )
        assert shared_partial.finish_partial_by_platform() == {
            arm_ref: {"linux/amd64": 5_000_000}
        }

    # Transfer order & observed per-target blobs are preserved (west before east).
    order_tracker = image_build._BuildPullTracker(
        {"east:1": east_mirror, "west:1": west_mirror},
        default_platform="linux/amd64",
    )
    order_tracker.feed(
        (
            f"#5 [w 1/1] FROM {west_mirror}\n"
            f"#5 {layer_a} 500.0MB / 500.0MB 1.0s done\n"
            "#5 DONE 1.1s\n"
            f"#6 [e 1/1] FROM {east_mirror}\n"
            f"#6 {layer_b} 10.0MB / 10.0MB 0.2s done\n"
            "#6 DONE 0.3s\n"
        ).encode()
    )
    assert order_tracker.finish_pulled_targets() == [
        [west_mirror, "linux/amd64"],
        [east_mirror, "linux/amd64"],
    ]
    assert order_tracker.finish_pulled_blobs() == {
        east_mirror: {"linux/amd64": [layer_b]},
        west_mirror: {"linux/amd64": [layer_a]},
    }

    # Exact full-ref matching: when an east ref is a literal suffix of a west ref
    # sharing the same digest, a west-only fetch must attribute ONLY to west.
    east_suffix = f"us-east1-docker.pkg.dev/p/img@{shared_digest}"
    west_super = f"us-west1-docker.pkg.dev/wrap/{east_suffix}"
    suffix_tracker = image_build._BuildPullTracker(
        {"east:1": east_suffix, "west:1": west_super},
        default_platform="linux/amd64",
    )
    suffix_tracker.feed(
        (
            f"#5 [1/2] FROM {west_super}\n"
            f"#5 {layer_a} 500.0MB / 500.0MB 1.0s done\n"
            "#5 DONE 1.1s\n"
        ).encode()
    )
    assert suffix_tracker.finish() == ([west_super], {})
    assert suffix_tracker.finish_pulled_targets() == [[west_super, "linux/amd64"]]
    assert suffix_tracker.finish_pulled_blobs() == {
        west_super: {"linux/amd64": [layer_a]}
    }

    # Partial blobs already downloaded by a completed pull in the same builder
    # are excluded from partial totals (100 MB completed + 100 MB shared + 10 MB
    # partial -> only 10 MB partial remains).
    dedup_partial_tracker = image_build._BuildPullTracker(
        {"a:1": arm_ref, "b:1": amd_ref}, default_platform="linux/amd64"
    )
    dedup_partial_tracker.feed(
        (
            f"#5 [a 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 100.0MB / 100.0MB 0.5s done\n"
            "#5 DONE 0.6s\n"
            f"#6 [b 1/1] FROM {amd_ref}\n"
            f"#6 {layer_a} 100.0MB / 100.0MB 0.1s done\n"
            f"#6 {layer_b} 10.0MB / 50.0MB 0.2s\n"
        ).encode()
    )
    assert dedup_partial_tracker.finish_partial_blobs_by_platform() == {
        amd_ref: {"linux/amd64": {layer_b: 10_000_000}}
    }
    assert dedup_partial_tracker.finish_partial_by_platform() == {
        amd_ref: {"linux/amd64": 10_000_000}
    }
    assert dedup_partial_tracker.finish() == ([arm_ref], {amd_ref: 10_000_000})

    # Shared partial blob across DIFFERENT platforms (linux/amd64 and linux/arm64)
    # within one builder deduplicates to 100 MB (not 200 MB), retaining max bytes.
    xplat_partial = image_build._BuildPullTracker(
        {"a:1": arm_ref}, default_platform="linux/amd64"
    )
    xplat_partial.feed(
        (
            f"#5 [linux/amd64 1/1] FROM {arm_ref}\n"
            f"#5 {layer_a} 80.0MB / 100.0MB 0.3s\n"
            f"#6 [linux/arm64 1/1] FROM {arm_ref}\n"
            f"#6 {layer_a} 100.0MB / 100.0MB 0.4s\n"
        ).encode()
    )
    assert xplat_partial.finish_partial_blobs_by_platform() == {
        arm_ref: {"linux/amd64": {layer_a: 100_000_000}}
    }
    assert xplat_partial.finish_partial_by_platform() == {
        arm_ref: {"linux/amd64": 100_000_000}
    }
    assert xplat_partial.finish() == ([], {arm_ref: 100_000_000})

    # BuildKit automatic platform ARGs ($BUILDPLATFORM, $TARGETPLATFORM,
    # $BUILDOS/$BUILDARCH): on an amd64 builder targeting linux/arm64,
    # `FROM --platform=$BUILDPLATFORM <ref> AS native` records linux/amd64
    # (NOT the arm64 target default).
    auto_plat_df = tmp_path / "auto-platform.Dockerfile"
    auto_plat_df.write_text(
        f"FROM --platform=$BUILDPLATFORM {amd_ref} AS native\n"
        f"FROM --platform=$BUILDOS/$BUILDARCH {west_mirror} AS splitbuild\n"
        f"FROM --platform=$TARGETPLATFORM {arm_ref} AS target\n"
    )
    auto_stages = image_build._dockerfile_stage_platforms(
        auto_plat_df,
        {"amd:1": amd_ref, "west:1": west_mirror, "arm:1": arm_ref},
        build_platform="linux/amd64",
        target_platform="linux/arm64",
    )
    assert auto_stages[("native", amd_ref)] == "linux/amd64"
    assert auto_stages[("splitbuild", west_mirror)] == "linux/amd64"
    assert auto_stages[("target", arm_ref)] == "linux/arm64"
    auto_tracker = image_build._BuildPullTracker(
        {"amd:1": amd_ref, "arm:1": arm_ref},
        default_platform="linux/arm64",
        stage_platforms=auto_stages,
    )
    auto_tracker.feed(
        (
            f"#5 [native 1/1] FROM {amd_ref}\n"
            f"#5 {layer_a} 50.0MB / 50.0MB 0.3s done\n"
            "#5 DONE 0.4s\n"
            f"#6 [target 1/1] FROM {arm_ref}\n"
            f"#6 {layer_b} 60.0MB / 60.0MB 0.3s done\n"
            "#6 DONE 0.4s\n"
        ).encode()
    )
    assert auto_tracker.finish_platforms() == {
        amd_ref: ["linux/amd64"],
        arm_ref: ["linux/arm64"],
    }

    # BuildKit fetch headers with arbitrary OCI platforms (e.g. linux/s390x,
    # linux/ppc64le, windows/amd64) parse the full OCI platform token while
    # `[1/1]` and bare `[stage 1/1]` headers stay on stage/default matching.
    oci_plat_tracker = image_build._BuildPullTracker(
        {"s390:1": amd_ref, "ppc:1": arm_ref},
        default_platform="linux/amd64",
    )
    oci_plat_tracker.feed(
        (
            f"#5 [linux/s390x 1/1] FROM {amd_ref}\n"
            f"#5 {layer_a} 50.0MB / 50.0MB 0.3s done\n"
            "#5 DONE 0.4s\n"
            f"#6 [linux/ppc64le stage 1/1] FROM {arm_ref}\n"
            f"#6 {layer_b} 60.0MB / 60.0MB 0.3s done\n"
            "#6 DONE 0.4s\n"
        ).encode()
    )
    assert oci_plat_tracker.finish_platforms() == {
        amd_ref: ["linux/s390x"],
        arm_ref: ["linux/ppc64le"],
    }
    assert oci_plat_tracker.finish_pulled_targets() == [
        [amd_ref, "linux/s390x"],
        [arm_ref, "linux/ppc64le"],
    ]

    # Security: external Dockerfile syntax frontends (`# syntax=...`) are
    # fetched & executed by BuildKit on the builder host platform (`host_platform()`),
    # never the `--platform` output target — both when frontend-only and when
    # the same ref is also used in a `FROM` stage.
    frontend_ref = "us-west1-docker.pkg.dev/p/ge/syntax-frontend@sha256:" + "7" * 64
    layer_f = "sha256:" + "8" * 64
    fe_only_tracker = image_build._BuildPullTracker(
        {"syntax:1": frontend_ref, "base:1": arm_ref},
        default_platform="linux/arm64",
        builder_platform="linux/amd64",
        frontend_refs=frozenset({frontend_ref}),
    )
    fe_only_tracker.feed(
        (
            f"#2 resolve image config for docker-image://{frontend_ref}\n"
            f"#2 {layer_f} 40.0MB / 40.0MB 0.3s done\n"
            "#2 DONE 0.4s\n"
            f"#3 [1/1] FROM {arm_ref}\n"
            f"#3 {layer_b} 60.0MB / 60.0MB 0.3s done\n"
            "#3 DONE 0.4s\n"
        ).encode()
    )
    assert fe_only_tracker.finish_pulled_targets() == [
        [frontend_ref, "linux/amd64"],
        [arm_ref, "linux/arm64"],
    ]

    # Same ref used as both `# syntax=...` frontend and `FROM` base in an arm64
    # build on an amd64 builder: frontend step -> amd64, FROM step -> arm64.
    dual_fe_tracker = image_build._BuildPullTracker(
        {"dual:1": frontend_ref},
        default_platform="linux/arm64",
        builder_platform="linux/amd64",
        frontend_refs=frozenset({frontend_ref}),
        stage_platforms={("stage-0", frontend_ref): None},
    )
    dual_fe_tracker.feed(
        (
            f"#2 docker-image://{frontend_ref}\n"
            f"#2 {layer_f} 40.0MB / 40.0MB 0.3s done\n"
            "#2 DONE 0.4s\n"
            f"#3 [1/1] FROM {frontend_ref}\n"
            f"#3 {layer_b} 60.0MB / 60.0MB 0.3s done\n"
            "#3 DONE 0.4s\n"
        ).encode()
    )
    assert dual_fe_tracker.finish_pulled_targets() == [
        [frontend_ref, "linux/amd64"],
        [frontend_ref, "linux/arm64"],
    ]
