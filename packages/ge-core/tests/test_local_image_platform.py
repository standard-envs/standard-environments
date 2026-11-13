"""The local Docker lane names the manifest's platform for an image the host
runs under emulation, at staging, build and run, and refuses one it cannot run."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from test_image_sources import source_task
from test_source_approval import BASE, approve

from ge_core.harbor import image_build
from ge_core.harbor.image_build import TaskImageBuilder, TaskImageBuildError
from ge_core.harbor.image_sources import inspect_image_sources
from ge_core.harbor.local_image_staging import (
    ImagePlatformUnavailable,
    LocalImageUnavailable,
    choose_platform,
    emulated_platforms,
    local_image_platforms,
    manifest_platforms,
    stage_local_images,
)
from ge_core.harbor.pinned_environment import pin_overlay

REPO = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge"
DIGEST = "sha256:6128f15e1e8da83f26c9a407e647ae20e7f6e0a47dd60ac8353bfc70363eeea5"
REMOTE = f"{REPO}/apex-agents-v1.1-grader@{DIGEST}"
LOCAL = "apex-agents-v1.1-grader:1"
ARM = "linux/arm64"


def _index(*platforms: tuple[str, str]) -> str:
    """Index."""
    return json.dumps(
        {
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {"platform": {"os": os_name, "architecture": arch}}
                for os_name, arch in platforms
            ],
        }
    )


AMD64_ONLY = _index(("linux", "amd64"), ("unknown", "unknown"))
MULTI_ARCH = _index(("linux", "amd64"), ("linux", "arm64"), ("unknown", "unknown"))
BUILDX_WITH_AMD64 = "Name: x\nPlatforms: linux/arm64, linux/amd64*, linux/amd64/v2\n"
BUILDX_NATIVE_ONLY = "Name: x\nPlatforms: linux/arm64\n"


class _Docker:
    """Fake daemon on an arm64 host: serves `manifest`, `buildx inspect`, pull."""

    def __init__(self, manifest: str, buildx: str = BUILDX_WITH_AMD64) -> None:
        """Init  ."""
        self.manifest, self.buildx = manifest, buildx
        self.calls: list[list[str]] = []
        self.local: str | None = None

    def __call__(self, argv, **kwargs):
        """Call  ."""
        self.calls.append(list(argv))
        words = [a for a in argv[1:] if a not in ("--config",)]
        if argv[1] == "--config":
            words = argv[3:]
        verb = words[0]
        if verb == "image":
            if self.local is None:
                return subprocess.CompletedProcess(argv, 1, "", "No such image")
            return subprocess.CompletedProcess(
                argv, 0, f'{self.local} ["{REMOTE}"]\n', ""
            )
        if verb == "manifest":
            return subprocess.CompletedProcess(argv, 0, self.manifest, "")
        if verb == "buildx":
            assert words[1:] == ["inspect", "default"], words
            return subprocess.CompletedProcess(argv, 0, self.buildx, "")
        if verb == "pull":
            if "--platform" in words:
                self.local = words[words.index("--platform") + 1]
            else:
                self.local = ARM
        return subprocess.CompletedProcess(argv, 0, "", "")

    def pull(self) -> list[str]:
        """Pull."""
        return next(c for c in self.calls if "pull" in c)


def test_manifest_platforms_skip_attestations_and_single_images() -> None:
    """Test manifest platforms skip attestations and single images."""
    assert manifest_platforms(AMD64_ONLY) == ["linux/amd64"]
    assert manifest_platforms(MULTI_ARCH) == ["linux/amd64", "linux/arm64"]
    assert manifest_platforms('{"config": {}}') is None
    assert manifest_platforms("not json") is None
    assert emulated_platforms(BUILDX_WITH_AMD64) == {"linux/arm64", "linux/amd64"}


def test_choice_prefers_native_then_an_emulated_manifest_platform() -> None:
    """Test choice prefers native then an emulated manifest platform."""
    both = {"linux/arm64", "linux/amd64"}
    assert choose_platform("r", ["linux/amd64", ARM], ARM, both) == (ARM, False)
    assert choose_platform("r", ["linux/amd64"], ARM, both) == ("linux/amd64", True)
    # decided from the manifest, not hard-coded: an arm64-only image on amd64
    assert choose_platform("r", [ARM], "linux/amd64", both) == (ARM, True)


def test_amd64_only_index_on_arm64_stages_with_the_platform_set(caplog) -> None:
    """Test amd64 only index on arm64 stages with the platform set."""
    docker = _Docker(AMD64_ONLY)
    with caplog.at_level("WARNING"):
        staged = stage_local_images({LOCAL: REMOTE}, run=docker, host=ARM)
    assert staged == [LOCAL]
    pull = docker.pull()
    assert pull[pull.index("--platform") + 1] == "linux/amd64"
    assert "linux/amd64 only; running under emulation on linux/arm64" in caplog.text
    # a cached non-native variant is pulled again, so a native one can replace it
    assert stage_local_images({LOCAL: REMOTE}, run=docker, host=ARM) == [LOCAL]


def test_multi_arch_image_keeps_the_native_platform() -> None:
    """Test multi arch image keeps the native platform."""
    docker = _Docker(MULTI_ARCH)
    stage_local_images({LOCAL: REMOTE}, run=docker, host=ARM)
    pull = docker.pull()
    assert pull[pull.index("--platform") + 1] == ARM
    assert not any(c[1:3] == ["buildx", "inspect"] for c in docker.calls)


def test_an_image_with_no_usable_platform_fails_by_name() -> None:
    """Test an image with no usable platform fails by name."""
    docker = _Docker(_index(("linux", "s390x")))
    with pytest.raises(
        ImagePlatformUnavailable, match="s390x only; this host is linux/arm64"
    ):
        stage_local_images({LOCAL: REMOTE}, run=docker, host=ARM)
    assert not any("pull" in c for c in docker.calls)
    assert issubclass(ImagePlatformUnavailable, LocalImageUnavailable)


def test_a_host_without_emulation_gets_an_actionable_error() -> None:
    """Test a host without emulation gets an actionable error."""
    docker = _Docker(AMD64_ONLY, buildx=BUILDX_NATIVE_ONLY)
    with pytest.raises(ImagePlatformUnavailable, match="Rosetta|emulation"):
        stage_local_images({LOCAL: REMOTE}, run=docker, host=ARM)


def test_local_image_platforms_reports_native_and_emulated_images() -> None:
    """Test local image platforms reports native and emulated images."""
    docker = _Docker(AMD64_ONLY)
    docker.local = "linux/amd64"
    assert local_image_platforms([REMOTE], run=docker) == {REMOTE: "linux/amd64"}


SERVICES = {
    "main": {"image": LOCAL},
    "grader": {"build": {"context": "."}},
    "plain": {"image": "other:1"},
}


def test_overlay_sets_platform_on_services_that_run_or_build_an_emulated_image() -> (
    None
):
    """Test overlay sets platform on services that run or build an emulated image."""
    aliases = {LOCAL: REMOTE}
    overlay = pin_overlay(aliases, SERVICES, {REMOTE: "linux/amd64"})["services"]
    assert overlay["main"] == {"image": REMOTE, "platform": "linux/amd64"}
    assert overlay["grader"]["platform"] == "linux/amd64"
    assert "docker-image://" + REMOTE in json.dumps(overlay["grader"])
    assert "plain" not in overlay


def test_overlay_leaves_native_images_without_a_platform() -> None:
    """Test overlay leaves native images without a platform."""
    overlay = pin_overlay({LOCAL: REMOTE}, SERVICES, {})["services"]
    assert "platform" not in overlay["main"] and "platform" not in overlay["grader"]


def test_overlay_pins_the_platform_of_a_prebuilt_service_already_at_the_digest() -> (
    None
):
    """Test overlay pins the platform of a prebuilt service already at the digest."""
    overlay = pin_overlay(
        {LOCAL: REMOTE}, {"main": {"image": REMOTE}}, {REMOTE: "linux/amd64"}
    )
    assert overlay == {"services": {"main": {"platform": "linux/amd64"}}}


def test_a_service_needing_two_platforms_is_refused() -> None:
    """Test a service needing two platforms is refused."""
    other = f"{REPO}/other@sha256:{'c' * 64}"
    with pytest.raises(ImagePlatformUnavailable, match="different platforms"):
        pin_overlay(
            {LOCAL: REMOTE, "o:1": other},
            {"grader": {"build": {"context": "."}}},
            {REMOTE: "linux/amd64", other: ARM},
        )


# ---- source builds (BuildKit) ----------------------------------------------
async def _build(
    tmp_path,
    monkeypatch,
    host: str,
    manifest: str,
    buildx=BUILDX_WITH_AMD64,
    config: str = "",
):
    """Build."""
    root = source_task(tmp_path / "task", approved=False)
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    approve(root, {"alpine:3.22": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": BASE},
    )
    monkeypatch.setattr(image_build, "host_platform", lambda: host)
    calls: list[tuple[str, ...]] = []

    async def command(*args, **kwargs):
        """Command."""
        calls.append(args)
        if args[:3] == ("buildx", "imagetools", "inspect"):
            return config if "--format" in args else manifest
        if args[:2] == ("buildx", "inspect"):
            return buildx
        if args[:2] == ("image", "inspect"):
            return "sha256:" + "a" * 64
        if args[0] == "inspect":
            name = args[-1].removesuffix("-proxy").removesuffix("-netns")
            return json.dumps({name + "-network": {"IPAddress": "172.18.0.2"}})
        return ""

    monkeypatch.setattr(builder, "command", command)
    try:
        await builder.build(10)
    finally:
        await builder.close()
    return calls


def _build_call(calls):
    """Build call."""
    return next(c for c in calls if c[:2] == ("buildx", "build"))


@pytest.mark.asyncio
async def test_amd64_only_base_builds_with_platform_on_arm64(tmp_path, monkeypatch):
    """Test amd64 only base builds with platform on arm64."""
    calls = await _build(tmp_path, monkeypatch, ARM, AMD64_ONLY)
    call = _build_call(calls)
    assert call[call.index("--platform") + 1] == "linux/amd64"


@pytest.mark.asyncio
async def test_multi_arch_base_builds_natively_on_arm64(tmp_path, monkeypatch):
    """Test multi arch base builds natively on arm64."""
    calls = await _build(tmp_path, monkeypatch, ARM, MULTI_ARCH)
    assert "--platform" not in _build_call(calls)


@pytest.mark.asyncio
async def test_amd64_host_makes_no_platform_lookup(tmp_path, monkeypatch):
    """Test amd64 host makes no platform lookup."""
    calls = await _build(tmp_path, monkeypatch, "linux/amd64", AMD64_ONLY)
    assert "--platform" not in _build_call(calls)
    assert not any(c[:3] == ("buildx", "imagetools", "inspect") for c in calls)


@pytest.mark.asyncio
async def test_base_with_no_usable_platform_fails_the_build_by_name(
    tmp_path, monkeypatch
):
    """Test base with no usable platform fails the build by name."""
    with pytest.raises(TaskImageBuildError, match="cannot run it"):
        await _build(tmp_path, monkeypatch, ARM, _index(("linux", "s390x")))


def test_a_warning_before_the_manifest_json_does_not_hide_it() -> None:
    """Test a warning before the manifest json does not hide it."""
    assert manifest_platforms("WARNING: low disk\n" + AMD64_ONLY) == ["linux/amd64"]


def test_a_failed_builder_probe_is_not_reported_as_missing_emulation() -> None:
    """Test a failed builder probe is not reported as missing emulation."""

    def run(argv, **kwargs):
        """Run."""
        verb = argv[1]
        if verb == "manifest":
            return subprocess.CompletedProcess(argv, 0, AMD64_ONLY, "")
        if verb == "buildx":
            return subprocess.CompletedProcess(argv, 1, "", "daemon not running")
        return subprocess.CompletedProcess(argv, 1, "", "No such image")

    with pytest.raises(
        LocalImageUnavailable, match="builder's platforms failed: daemon"
    ):
        stage_local_images({LOCAL: REMOTE}, run=run, host=ARM)


def test_a_build_service_not_using_the_emulated_alias_stays_native(tmp_path) -> None:
    """Test a build service not using the emulated alias stays native."""
    (tmp_path / "Dockerfile").write_text("FROM python:3.12\n")
    (tmp_path / "Dockerfile.grader").write_text(f"FROM {LOCAL}\n")
    services = {
        "other": {"build": {"context": str(tmp_path), "dockerfile": "Dockerfile"}},
        "grader": {
            "build": {"context": str(tmp_path), "dockerfile": "Dockerfile.grader"}
        },
    }
    overlay = pin_overlay({LOCAL: REMOTE}, services, {REMOTE: "linux/amd64"})[
        "services"
    ]
    assert "platform" not in overlay["other"]
    assert overlay["grader"]["platform"] == "linux/amd64"


def test_an_unreadable_dockerfile_keeps_the_platform(tmp_path) -> None:
    """Test an unreadable dockerfile keeps the platform."""
    services = {"grader": {"build": {"context": str(tmp_path / "missing")}}}
    overlay = pin_overlay({LOCAL: REMOTE}, services, {REMOTE: "linux/amd64"})[
        "services"
    ]
    assert overlay["grader"]["platform"] == "linux/amd64"


@pytest.mark.asyncio
async def test_an_unreadable_base_manifest_leaves_buildkits_own_choice(
    tmp_path, monkeypatch
):
    """Test an unreadable base manifest leaves buildkits own choice."""
    root = source_task(tmp_path / "task", approved=False)
    (root / "environment/Dockerfile").write_text("FROM alpine:3.22\n")
    approve(root, {"alpine:3.22": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": BASE},
    )
    monkeypatch.setattr(image_build, "host_platform", lambda: ARM)

    async def command(*args, **kwargs):
        """Command."""
        if args[:3] == ("buildx", "imagetools", "inspect"):
            raise TaskImageBuildError("registry unreachable")
        return ""

    monkeypatch.setattr(builder, "command", command)
    recipe = next(iter(builder.sources.recipes))
    assert await builder._dependency_platform(recipe) is None


@pytest.mark.asyncio
async def test_bases_for_different_platforms_are_refused(tmp_path, monkeypatch):
    """Test bases for different platforms are refused."""
    root = source_task(tmp_path / "task", approved=False)
    approve(root, {"alpine:3.22": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": BASE},
    )
    monkeypatch.setattr(image_build, "host_platform", lambda: ARM)
    builder.platforms["tests/x"] = "linux/amd64"
    builder.platforms["tests/y"] = "linux/riscv64"
    recipe = next(iter(builder.sources.recipes))

    async def inspect(*args, **kwargs):
        """Inspect."""
        return BUILDX_WITH_AMD64

    monkeypatch.setattr(builder, "command", inspect)
    aliases = {
        "x": type("A", (), {"key": "tests/x"})(),
        "y": type("A", (), {"key": "tests/y"})(),
    }
    monkeypatch.setattr(builder, "sources", SimpleNamespace(aliases=aliases))
    from dataclasses import replace

    recipe = replace(recipe, dependencies=("x", "y"))
    with pytest.raises(TaskImageBuildError, match="no platform in common"):
        await builder._dependency_platform(recipe)


@pytest.mark.asyncio
async def test_a_recipe_built_from_an_emulated_sibling_inherits_its_platform(
    tmp_path, monkeypatch
):
    """Test a recipe built from an emulated sibling inherits its platform."""
    root = source_task(tmp_path / "task", approved=False)
    approve(root, {"alpine:3.22": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": BASE},
    )
    monkeypatch.setattr(image_build, "host_platform", lambda: ARM)
    builder.platforms["tests/base"] = "linux/amd64"
    from dataclasses import replace

    recipe = replace(next(iter(builder.sources.recipes)), dependencies=("base",))

    async def inspect(*args, **kwargs):
        """Inspect."""
        return BUILDX_WITH_AMD64

    monkeypatch.setattr(builder, "command", inspect)
    aliases = {"base": type("A", (), {"key": "tests/base"})()}
    monkeypatch.setattr(builder, "sources", SimpleNamespace(aliases=aliases))
    assert await builder._dependency_platform(recipe) == "linux/amd64"


def test_a_declared_service_platform_that_conflicts_is_refused() -> None:
    """Test a declared service platform that conflicts is refused."""
    services = {"main": {"image": LOCAL, "platform": ARM}}
    with pytest.raises(ImagePlatformUnavailable, match="declares platform linux/arm64"):
        pin_overlay({LOCAL: REMOTE}, services, {REMOTE: "linux/amd64"})
    same = {"main": {"image": LOCAL, "platform": "linux/amd64"}}
    assert (
        pin_overlay({LOCAL: REMOTE}, same, {REMOTE: "linux/amd64"})["services"]["main"][
            "platform"
        ]
        == "linux/amd64"
    )


def test_an_alias_passed_through_a_build_arg_is_consumed(tmp_path) -> None:
    """Test an alias passed through a build arg is consumed."""
    (tmp_path / "Dockerfile").write_text("ARG BASE\nFROM ${BASE}\n")
    services = {
        "grader": {
            "build": {"context": str(tmp_path), "args": {"BASE": LOCAL}},
        }
    }
    overlay = pin_overlay({LOCAL: REMOTE}, services, {REMOTE: "linux/amd64"})[
        "services"
    ]
    assert overlay["grader"]["platform"] == "linux/amd64"


def test_a_build_arg_that_only_labels_the_image_is_not_a_base(tmp_path) -> None:
    """Test a build arg that only labels the image is not a base."""
    (tmp_path / "Dockerfile").write_text(
        "ARG TAG\nARG BASE\nFROM python:3.12\nLABEL org.tag=$TAG\n"
    )
    services = {"grader": {"build": {"context": str(tmp_path), "args": {"TAG": LOCAL}}}}
    overlay = pin_overlay({LOCAL: REMOTE}, services, {REMOTE: "linux/amd64"})[
        "services"
    ]
    assert "platform" not in overlay["grader"]


@pytest.mark.asyncio
async def test_bases_with_no_common_platform_fail_even_when_one_is_native(
    tmp_path, monkeypatch
):
    """Test bases with no common platform fail even when one is native."""
    root = source_task(tmp_path / "task", approved=False)
    other = "docker.io/library/python@sha256:" + "d" * 64
    approve(root, {"alpine:3.22": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": BASE},
    )
    builder.registry_images = {"alpine:3.22": BASE, "python:3": other}
    monkeypatch.setattr(image_build, "host_platform", lambda: ARM)
    manifests = {BASE: _index(("linux", "arm64")), other: AMD64_ONLY}

    async def command(*args, **kwargs):
        """Command."""
        if args[:3] == ("buildx", "imagetools", "inspect"):
            return manifests[args[-1]]
        return BUILDX_WITH_AMD64

    monkeypatch.setattr(builder, "command", command)
    from dataclasses import replace

    recipe = replace(
        next(iter(builder.sources.recipes)), dependencies=("alpine:3.22", "python:3")
    )
    with pytest.raises(TaskImageBuildError, match="no platform in common"):
        await builder._dependency_platform(recipe)


def test_the_host_platform_comes_from_the_daemon(monkeypatch) -> None:
    """Test the host platform comes from the daemon."""
    from ge_core.harbor import local_image_staging as staging

    staging._cached_host_platform.cache_clear()

    def fake(argv, **kwargs):
        """Fake."""
        return subprocess.CompletedProcess(argv, 0, "linux/aarch64\n", "")

    monkeypatch.setattr(staging.subprocess, "run", fake)
    monkeypatch.setattr(staging._platform, "machine", lambda: "x86_64")  # Rosetta
    try:
        assert staging.host_platform() == ARM
    finally:
        staging._cached_host_platform.cache_clear()


def test_a_native_single_manifest_pull_needs_no_builder_probe() -> None:
    """Test a native single manifest pull needs no builder probe."""
    other = "docker.io/library/alpine@sha256:" + "a" * 64
    pulled: list[bool] = []

    def run(argv, **kwargs):
        """Run."""
        verb = argv[1]
        assert argv[1:3] != ["buildx", "inspect"], "native pulls must not probe"
        if verb == "image":
            if not pulled:
                return subprocess.CompletedProcess(argv, 1, "", "none")
            return subprocess.CompletedProcess(argv, 0, f'{ARM} ["{other}"]\n', "")
        if verb == "pull":
            pulled.append(True)
        out = '{"config": {}}' if verb == "manifest" else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    assert stage_local_images({"a:1": other}, run=run, host=ARM) == ["a:1"]


def test_a_native_image_alone_sets_no_platform_but_still_constrains() -> None:
    """Test a native image alone sets no platform but still constrains."""
    other = f"{REPO}/amd@sha256:{'e' * 64}"
    one = {"grader": {"build": {"context": "."}}}
    plats = {REMOTE: ARM}
    assert (
        "platform"
        not in pin_overlay({LOCAL: REMOTE}, one, plats, ARM)["services"]["grader"]
    )
    mixed = {REMOTE: ARM, other: "linux/amd64"}
    with pytest.raises(ImagePlatformUnavailable, match="different platforms"):
        pin_overlay({LOCAL: REMOTE, "a:1": other}, one, mixed, ARM)


def test_single_image_config_platforms_are_read() -> None:
    """Test single image config platforms are read."""
    from ge_core.harbor.local_image_staging import image_config_platforms

    assert image_config_platforms('{"os":"linux","architecture":"amd64"}') == [
        "linux/amd64"
    ]
    assert image_config_platforms(
        '{"linux/arm64":{"os":"linux","architecture":"arm64"}}'
    ) == [ARM]
    assert image_config_platforms("nope") == []


@pytest.mark.asyncio
async def test_a_single_image_base_contributes_its_config_platform(
    tmp_path, monkeypatch
):
    """Test a single image base contributes its config platform."""
    calls = await _build(
        tmp_path, monkeypatch, ARM, '{"config": {}}', config='{"architecture":"amd64"}'
    )
    call = _build_call(calls)
    assert call[call.index("--platform") + 1] == "linux/amd64"


def test_a_native_image_still_conflicts_with_a_declared_other_platform() -> None:
    """A service declaring amd64 over an image staged as arm64 is refused."""
    services = {"main": {"image": LOCAL, "platform": "linux/amd64"}}
    with pytest.raises(ImagePlatformUnavailable, match="staged as linux/arm64"):
        pin_overlay({LOCAL: REMOTE}, services, {REMOTE: ARM}, ARM)


@pytest.mark.parametrize(
    ("declared", "staged"),
    [("linux/arm64/v8", ARM), ("linux/aarch64", ARM), ("linux/x86_64", "linux/amd64")],
)
def test_a_declared_variant_or_alias_of_the_staged_platform_is_not_a_conflict(
    declared: str, staged: str
) -> None:
    """A variant or another arch spelling names the platform the daemon reports."""
    services = {"main": {"image": LOCAL, "platform": declared}}
    overlay = pin_overlay({LOCAL: REMOTE}, services, {REMOTE: staged}, staged)
    assert "platform" not in overlay["services"]["main"]


def test_a_central_single_manifest_image_is_checked_after_the_pull() -> None:
    """A central amd64-only single image on a host that cannot emulate is refused."""
    state = {"pulled": False}

    def run(argv, **kwargs):
        """Fake daemon serving a single-image manifest and a native-only builder."""
        verb = argv[1]
        if verb == "image":
            if not state["pulled"]:
                return subprocess.CompletedProcess(argv, 1, "", "none")
            return subprocess.CompletedProcess(
                argv, 0, f'linux/amd64 ["{REMOTE}"]\n', ""
            )
        if verb == "pull":
            state["pulled"] = True
        out = {"manifest": '{"config": {}}', "buildx": BUILDX_NATIVE_ONLY}.get(verb, "")
        return subprocess.CompletedProcess(argv, 0, out, "")

    with pytest.raises(LocalImageUnavailable, match="does not carry"):
        stage_local_images({LOCAL: REMOTE}, run=run, host=ARM)
    assert state["pulled"]


@pytest.mark.asyncio
async def test_the_host_platform_probe_runs_off_the_event_loop(tmp_path, monkeypatch):
    """`docker info` is a subprocess, so the platform check must run off the loop."""
    root = source_task(tmp_path / "task", approved=False)
    approve(root, {"alpine:3.22": BASE})
    builder = TaskImageBuilder(
        inspect_image_sources(root),
        "environment",
        tmp_path / "receipt",
        registry_images={"alpine:3.22": BASE},
    )
    loop_thread = threading.get_ident()
    probed_on: list[int] = []

    def host() -> str:
        """Record the thread the probe runs on and report an emulated host."""
        probed_on.append(threading.get_ident())
        return ARM

    monkeypatch.setattr(image_build, "host_platform", host)

    async def command(*args, **kwargs):
        """Refuse the manifest read so the check returns without a registry."""
        raise TaskImageBuildError("registry unreachable")

    monkeypatch.setattr(builder, "command", command)
    recipe = next(iter(builder.sources.recipes))
    await builder._dependency_platform(recipe)
    assert probed_on and probed_on[0] != loop_thread


def test_concurrent_first_host_platform_calls_run_one_docker_info(monkeypatch) -> None:
    """Threads that ask for the host platform together run `docker info` once."""
    from ge_core.harbor import local_image_staging as staging

    staging._cached_host_platform.cache_clear()
    calls: list[int] = []

    def slow_info(argv, **kwargs):
        """Count the probe and hold it open long enough for the others to arrive."""
        calls.append(1)
        time.sleep(0.2)
        return subprocess.CompletedProcess(argv, 0, "linux/arm64\n", "")

    monkeypatch.setattr(staging.subprocess, "run", slow_info)
    workers = [threading.Thread(target=staging.host_platform) for _ in range(8)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        assert len(calls) == 1
    finally:
        staging._cached_host_platform.cache_clear()
