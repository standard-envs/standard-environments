"""Build steps whose tools ignore HTTP(S)_PROXY: stage defaults and build args."""

import asyncio
import json
import subprocess
import threading
from pathlib import Path

import pytest
from test_image_sources import source_task
from test_task_image_build import network_command_result

from ge_core.harbor.image_build import TOOL_PROXY_ARG, TaskImageBuilder
from ge_core.harbor.image_sources import inspect_image_sources


def test_a_stage_arg_follows_every_from_but_never_lands_in_a_heredoc():
    """Each stage defaults the name to its source argument; a heredoc line reading
    FROM is script text."""
    from ge_core.harbor.image_sources import with_stage_arg

    text = (
        "# syntax=docker/dockerfile:1.7\n"
        "FROM alpine:3 AS base\n"
        "RUN <<EOF\nFROM inside a heredoc\nEOF\n"
        "FROM \\\n  base\n"
        "RUN mvn -B package\n"
    )
    stage = "ARG GE_X\nARG X=${X:-$GE_X}\n"
    assert with_stage_arg(text, "X", "GE_X") == (
        "# syntax=docker/dockerfile:1.7\n"
        f"FROM alpine:3 AS base\n{stage}"
        "RUN <<EOF\nFROM inside a heredoc\nEOF\n"
        f"FROM \\\n  base\n{stage}"
        "RUN mvn -B package\n"
    )


def test_a_stage_default_never_reads_the_recipe():
    """What the recipe does with the name is left to Docker's ARG scoping, so a
    stage that sets it, reads it or declares it gets the same lines."""
    from ge_core.harbor.image_sources import with_stage_arg

    for body in ("", "ARG X\n", "ARG X=own\n", "ENV X own\n", "ENV\tX=own\n"):
        assert (
            with_stage_arg(f"ARG X=global\nFROM a\n{body}", "X", "GE_X")
            == f"ARG X=global\nFROM a\nARG GE_X\nARG X=${{X:-$GE_X}}\n{body}"
        )


@pytest.mark.docker
@pytest.mark.parametrize(
    ("head", "body", "compose", "want"),
    [
        ("", "", None, "-Da=1 -Db=2"),
        ("", "ARG X\n", None, "-Da=1 -Db=2"),
        ("", "ARG X=own\n", None, "own"),
        ("", "ENV X=env\n", None, "env"),
        ("ARG X=global\n", "ARG X\n", None, "global"),
        ("ARG X=global\n", "", None, "-Da=1 -Db=2"),
        ("", "", "compose", "compose"),
        ("", "ARG X\n", "compose", "compose"),
        ("", "ENV X=env\n", "compose", "env"),
    ],
)
def test_a_value_the_recipe_or_a_build_argument_gives_wins_over_the_stage_default(
    tmp_path, head, body, compose, want
):
    """A real BuildKit build: the proxy fills only what the recipe, a global ARG and
    Compose's build args leave unset, and a value with spaces stays one value."""
    from ge_core.harbor.image_sources import with_stage_arg

    recipe = f'{head}FROM alpine:3 AS b\n{body}RUN printf %s "$X" > /x\n'
    recipe += "FROM scratch\nCOPY --from=b /x /x\n"
    (tmp_path / "Dockerfile").write_text(with_stage_arg(recipe, "X", "GE_X"))
    args = ["--build-arg", "GE_X=-Da=1 -Db=2"]
    if compose:
        args += ["--build-arg", f"X={compose}"]
    subprocess.run(
        [
            "docker",
            "buildx",
            "build",
            "--builder",
            "default",
            *args,
            "--output",
            f"type=local,dest={tmp_path / 'out'}",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
    )
    assert (tmp_path / "out" / "x").read_text() == want


#: Tool variables behind the proxy: Maven, corepack and Yarn 2+ ignore it; npm 10 hangs.
TOOL_PROXY_NAMES = (
    "JAVA_TOOL_OPTIONS",
    "NODE_USE_ENV_PROXY",
    "YARN_HTTP_PROXY",
    "YARN_HTTPS_PROXY",
    "NPM_CONFIG_UPDATE_NOTIFIER",
)


async def test_run_steps_get_the_build_proxy_for_tools_that_ignore_it(
    tmp_path, monkeypatch
):
    """swe-gen-java and swe-gen-js on SE: Maven, corepack and Yarn 2+ ignore
    HTTP(S)_PROXY, so each stage defaults their variables to private build arguments."""
    root = source_task(tmp_path / "task")
    packaged = {p: p.read_bytes() for p in root.glob("*/Dockerfile")}
    sources = inspect_image_sources(root)
    builder = TaskImageBuilder(sources, "tests", tmp_path / "events.jsonl")
    calls, recipes = [], []

    async def command(*args, **kwargs):
        """Capture each build and the recipe copy it names."""
        calls.append(args)
        if args[:2] == ("buildx", "build"):
            recipes.append(Path(args[args.index("--file") + 1]).read_text())
            for output in args:
                if output.startswith("type=oci,dest="):
                    layout = Path(output.split("dest=", 1)[1].split(",", 1)[0])
                    layout.mkdir()
                    (layout / "index.json").write_text(
                        json.dumps({"manifests": [{"digest": "sha256:" + "a" * 64}]})
                    )
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        await builder.build(10)
        builds = [call for call in calls if call[:2] == ("buildx", "build")]
        assert len(builds) == 2
        url = builder.network.run_proxy_url
        host, port = url.removeprefix("http://").split(":")
        for call, recipe in zip(builds, recipes, strict=True):
            assert (
                f"{TOOL_PROXY_ARG}JAVA_TOOL_OPTIONS=-Dhttp.proxyHost={host} "
                f"-Dhttp.proxyPort={port} -Dhttps.proxyHost={host} "
                f"-Dhttps.proxyPort={port} "
                "-Daether.connector.http.useSystemProperties=true"
            ) in call
            assert f"{TOOL_PROXY_ARG}NODE_USE_ENV_PROXY=1" in call
            assert f"{TOOL_PROXY_ARG}YARN_HTTP_PROXY={url}" in call
            assert f"{TOOL_PROXY_ARG}YARN_HTTPS_PROXY={url}" in call
            # npm 10's update check can hang `npm install` behind the proxy
            assert f"{TOOL_PROXY_ARG}NPM_CONFIG_UPDATE_NOTIFIER=false" in call
            # a recipe's or Compose's own value for these names is never overwritten
            assert not any(v.split("=", 1)[0] in TOOL_PROXY_NAMES for v in call)
            for name in TOOL_PROXY_NAMES:
                default = f"ARG {name}=${{{name}:-${TOOL_PROXY_ARG}{name}}}\n"
                assert recipe.count(default) == recipe.count("FROM ")
        # the task's own recipes (and so their digests) are untouched
        assert {p: p.read_bytes() for p in packaged} == packaged
    finally:
        await builder.close()


async def test_a_recipe_setting_a_tool_proxy_variable_keeps_its_own(
    tmp_path, monkeypatch
):
    """Its own ENV wins by ARG scoping (test_image_sources' docker test), so the copy
    is built as usual, under private names, keeping `<Dockerfile>.dockerignore`."""
    root = source_task(tmp_path / "task")
    tests = root / "tests" / "Dockerfile"
    tests.write_text(
        tests.read_text() + "".join(f"ENV {n}=own\n" for n in TOOL_PROXY_NAMES)
    )
    (root / "environment" / "Dockerfile.dockerignore").write_text("secret\n")
    builder = TaskImageBuilder(
        inspect_image_sources(root), "tests", tmp_path / "e.jsonl"
    )
    calls = []

    async def command(*args, **kwargs):
        """Capture each build and emulate its OCI handoff."""
        calls.append(args)
        if args[:2] == ("buildx", "build"):
            file = Path(args[args.index("--file") + 1])
            calls.append(
                ("ignore", file.with_name(f"{file.name}.dockerignore").is_file())
            )
            for output in args:
                if output.startswith("type=oci,dest="):
                    layout = Path(output.split("dest=", 1)[1].split(",", 1)[0])
                    layout.mkdir()
                    (layout / "index.json").write_text(
                        json.dumps({"manifests": [{"digest": "sha256:" + "a" * 64}]})
                    )
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    try:
        await builder.build(10)
        builds = [call for call in calls if call[:2] == ("buildx", "build")]
        files = {Path(call[call.index("--file") + 1]) for call in builds}
        assert len(files) == 2 and tests not in files
        built = next(
            call for call in builds if "tests" in call[call.index("--file") + 1]
        )
        passed = {v.split("=", 1)[0] for v in built}
        assert {TOOL_PROXY_ARG + n for n in TOOL_PROXY_NAMES} <= passed
        assert not passed & set(TOOL_PROXY_NAMES)
        assert ("ignore", True) in calls
    finally:
        await builder.close()


async def test_a_cancelled_build_waits_for_the_proxy_copy_to_finish(
    tmp_path, monkeypatch
):
    """The copy lands in the builder's root, which `close()` removes after a cancel, so
    the cancel waits for the worker thread instead of leaving it running."""
    sources = inspect_image_sources(source_task(tmp_path / "task"))
    builder = TaskImageBuilder(sources, "tests", tmp_path / "events.jsonl")
    loop = asyncio.get_running_loop()
    running, release, finished = asyncio.Event(), threading.Event(), []

    def tool_proxied(recipe):
        """Hold the copy in its worker thread until the test releases it."""
        loop.call_soon_threadsafe(running.set)
        release.wait(5)
        finished.append(recipe.key)
        return tmp_path / "copy.Dockerfile", []

    async def command(*args, **kwargs):
        """Answer the cleanup's docker calls as the other builder tests do."""
        return network_command_result(args)

    monkeypatch.setattr(builder, "command", command)
    monkeypatch.setattr(builder, "tool_proxied", tool_proxied)
    recipe = sources.recipes[0]
    task = asyncio.create_task(builder.build_recipe(recipe, 10))
    try:
        await running.wait()
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished == [recipe.key]
    await builder.close()
